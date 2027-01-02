"""SFT and DPO fine-tuning dataset extraction, secret redaction, and leak-free splitting.

Exports verified VibeFab autonomous trajectories from `AuditStore` (`audit.sqlite` and
`.factory-state/runs/<run_id>/<iter>_<role>.json`) into ready-to-train JSONL datasets
compatible with Unsloth, Axolotl, LLaMA-Factory, and TRL.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from vibefab.audit import AuditStore, classify_role_event, normalize_lifecycle_stage
from vibefab.models import RunSummary, StatusLabel

DATASET_SCHEMA_VERSION = "1.0"
REDACTED_SECRET = "[REDACTED_SECRET]"

DatasetFormat = Literal["sft", "dpo", "both"]
DPOPairKind = Literal["build_rework", "merge_rework", "review_calibration"]

_COMPACTED_MARKER = "[compacted "

_FAILING_OR_NON_WINNING_DECISIONS: frozenset[str] = frozenset(
    {
        "error",
        "fail",
        "reject",
        "request_changes",
        "blocked",
        "rescope",
        "needs_rescope",
        "aborted",
        "pending_ci",
        "approve_merge_failed",
    }
)

_REJECTION_DECISIONS: frozenset[str] = frozenset({"fail", "reject", "request_changes"})

_PASSING_BUILD_DECISIONS: frozenset[str] = frozenset({"completed", "pass", "proceed", "done", ""})

_INTERNAL_GATE_ROLES: frozenset[str] = frozenset(
    {"test", "code_review", "security_review", "ux_ui_review", "accept"}
)

_LOCAL_REVIEWER_ROLES: frozenset[str] = frozenset({"code_review", "security_review"})

_MALFORMED_TOOL_MARKERS: tuple[str, ...] = (
    "malformed tool call",
    "invalid json in tool arguments",
    "failed to parse tool arguments",
    "unknown tool:",
)

# ---------------------------------------------------------------------------
# Deterministic Secret Redaction
# ---------------------------------------------------------------------------

# Whole-match secret patterns replaced completely with REDACTED_SECRET.
_WHOLE_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # PEM private keys (RSA, EC, OPENSSH, ED25519, PKCS8, etc.)
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    # Discord & Slack webhook URLs
    re.compile(
        r"https?://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]+"
    ),
    re.compile(r"https?://hooks\.slack\.com/services/[A-Za-z0-9_/\-]+"),
    # GitHub personal access tokens, OAuth/App tokens, fine-grained PATs
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,255}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,255}\b"),
    # Anthropic & OpenAI API keys
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,255}\b"),
    re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,255}\b"),
    # AWS access keys, Google API keys, Slack tokens
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,255}\b"),
)

# Group-preserving secret patterns where only group 2 (the secret value) is replaced.
_GROUP_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # DSN / DATABASE_URL embedded passwords: postgres://user:PASS@host/db
    re.compile(
        r"(\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|rediss?|amqps?|mssql)://"
        r"[^:/\s\"'`@]+:)([^@\s\"'`]+)(@)"
    ),
    # HTTP Authorization Bearer tokens
    re.compile(r"(?i)(\bBearer\s+)([A-Za-z0-9_\-\.=~+/]{12,})()"),
    # Explicit secret/api_key/token assignments with high-entropy-looking values
    re.compile(
        r"(?i)(\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|"
        r"aws_secret_access_key|github_token|openai_api_key|anthropic_api_key)"
        r"\s*[:=]\s*[\"']?)([A-Za-z0-9_\-+/=]{16,})([\"']?)"
    ),
)


def redact_secrets_in_text(text: str) -> tuple[str, int]:
    """Deterministically scrub sensitive credentials from `text`.

    Returns `(scrubbed_text, redactions_applied)`.
    """
    if not text:
        return text, 0
    total = 0
    current = text

    for pattern in _WHOLE_SECRET_PATTERNS:
        current, count = pattern.subn(REDACTED_SECRET, current)
        total += count

    for pattern in _GROUP_SECRET_PATTERNS:

        def _replace_group(match: re.Match[str]) -> str:
            nonlocal total
            secret_val = match.group(2)
            if REDACTED_SECRET in secret_val:
                return match.group(0)
            total += 1
            return f"{match.group(1)}{REDACTED_SECRET}{match.group(3)}"

        current = pattern.sub(_replace_group, current)

    return current, total


def redact_secrets_recursive(obj: Any) -> tuple[Any, int]:
    """Recursively redact secrets in nested dicts, lists, tuples, and strings."""
    if isinstance(obj, str):
        return redact_secrets_in_text(obj)
    if isinstance(obj, list):
        out_list: list[Any] = []
        total = 0
        for item in obj:
            scrubbed, count = redact_secrets_recursive(item)
            out_list.append(scrubbed)
            total += count
        return out_list, total
    if isinstance(obj, tuple):
        out_items: list[Any] = []
        total = 0
        for item in obj:
            scrubbed, count = redact_secrets_recursive(item)
            out_items.append(scrubbed)
            total += count
        return tuple(out_items), total
    if isinstance(obj, dict):
        out_dict: dict[Any, Any] = {}
        total = 0
        for key, val in obj.items():
            scrubbed_val, count = redact_secrets_recursive(val)
            out_dict[key] = scrubbed_val
            total += count
        return out_dict, total
    return obj, 0


# ---------------------------------------------------------------------------
# Configuration & Report Schemas
# ---------------------------------------------------------------------------


class DatasetExportOptions(BaseModel):
    """Options controlling SFT/DPO dataset extraction, filtering, redaction, and splitting."""

    target_repo: str | None = None
    all_repos: bool = False
    format: DatasetFormat = "both"
    roles: list[str] = Field(default_factory=list)
    only_merged: bool = True
    eval_split: float = Field(default=0.1, ge=0.0, le=0.5)
    max_chars_per_example: int = Field(default=128_000, ge=256)
    max_chars_per_dpo_example: int = Field(default=200_000, ge=512)
    compact_tool_outputs: bool = True
    max_tool_result_chars: int = Field(default=3_000, ge=256)
    redact_secrets: bool = True
    seed: int = 42
    strip_compacted: bool = False
    skip_malformed_tool_calls: bool = True


class DatasetStats(BaseModel):
    """Summary metrics for eligible SFT trajectories and DPO preference pairs."""

    target_repo: str | None = None
    all_repos: bool = False
    only_merged: bool = True
    runs_scanned: int = 0
    merged_runs: int = 0
    unique_issues: int = 0
    sft_total: int = 0
    compacted_sft_examples: int = 0
    sft_by_role: dict[str, int] = Field(default_factory=dict)
    sft_by_tier: dict[str, int] = Field(default_factory=dict)
    sft_by_model: dict[str, int] = Field(default_factory=dict)
    sft_by_repo: dict[str, int] = Field(default_factory=dict)
    sft_avg_tokens: float = 0.0
    sft_avg_turns: float = 0.0
    sft_avg_chars: float = 0.0
    dpo_total: int = 0
    compacted_dpo_examples: int = 0
    dpo_by_pair_kind: dict[str, int] = Field(default_factory=dict)
    dpo_by_role: dict[str, int] = Field(default_factory=dict)
    dpo_by_repo: dict[str, int] = Field(default_factory=dict)
    dpo_avg_chars: float = 0.0
    skipped_reasons: dict[str, int] = Field(default_factory=dict)
    readiness_status: str = ""
    readiness_guidance: str = ""


class DatasetExportResult(BaseModel):
    """Result returned by `export_dataset` including manifest path and aggregate counts."""

    output_dir: str
    manifest_path: str
    manifest: dict[str, Any]
    stats: DatasetStats
    files_written: dict[str, str] = Field(default_factory=dict)
    redactions_applied: int = 0


# ---------------------------------------------------------------------------
# Internal Helpers: Transcript Loading, Normalization & Splits
# ---------------------------------------------------------------------------


def _load_event_artifact(
    audit: AuditStore,
    event: dict[str, Any],
) -> dict[str, Any] | None:
    """Load the JSON transcript/output artifact for a role_events row."""
    raw_path = str(event.get("transcript_path") or "").strip()
    candidates: list[Path] = []
    if raw_path:
        candidates.append(Path(raw_path))
    run_id = str(event.get("run_id") or "").strip()
    role = str(event.get("role") or "").strip()
    iteration = int(event.get("iteration") or 0)
    if run_id and role and iteration > 0:
        candidates.append(audit.artifacts_dir / run_id / f"{iteration:02d}_{role}.json")

    for path in candidates:
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, dict):
                    return loaded
            except (OSError, json.JSONDecodeError):
                continue
    return None


def _normalize_tool_calls(raw_calls: Any) -> list[dict[str, Any]]:
    """Normalize assistant `tool_calls` entries into strict OpenAI chat-completions shape."""
    if not isinstance(raw_calls, list):
        return []
    normalized: list[dict[str, Any]] = []
    for idx, call in enumerate(raw_calls):
        if not isinstance(call, dict):
            continue
        func = call.get("function")
        if isinstance(func, dict):
            name = str(func.get("name") or "").strip()
            raw_args = func.get("arguments")
        else:
            name = str(call.get("name") or "").strip()
            raw_args = call.get("arguments")
        if not name:
            continue
        if isinstance(raw_args, str):
            args_str = raw_args
        else:
            args_str = json.dumps(raw_args if raw_args is not None else {}, ensure_ascii=False)
        call_id = str(call.get("id") or f"call_{idx + 1}")
        normalized.append(
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": args_str,
                },
            }
        )
    return normalized


def _normalize_messages(
    raw_transcript: Any,
    *,
    strip_compacted: bool = False,
) -> list[dict[str, Any]]:
    """Normalize a stored role transcript into clean OpenAI chat-completions messages."""
    if not isinstance(raw_transcript, list):
        return []
    messages: list[dict[str, Any]] = []
    for entry in raw_transcript:
        if not isinstance(entry, dict):
            continue
        role = str(entry.get("role") or "").strip().lower()
        if role not in {"system", "user", "assistant", "tool"}:
            continue
        content_raw = entry.get("content")
        content = "" if content_raw is None else str(content_raw)

        if role == "tool":
            if strip_compacted and _COMPACTED_MARKER in content:
                # Strip verbose compacted stub boilerplate to a compact marker.
                idx = content.find(_COMPACTED_MARKER)
                prefix = content[:idx].rstrip()
                content = f"{prefix}\n[compacted output omitted]" if prefix else "[compacted output omitted]"
            msg: dict[str, Any] = {
                "role": "tool",
                "tool_call_id": str(entry.get("tool_call_id") or ""),
                "content": content,
            }
            tool_name = str(entry.get("name") or "").strip()
            if tool_name:
                msg["name"] = tool_name
            messages.append(msg)
        elif role == "assistant":
            tool_calls = _normalize_tool_calls(entry.get("tool_calls"))
            if not content.strip() and not tool_calls:
                continue
            msg = {"role": "assistant", "content": content}
            if tool_calls:
                msg["tool_calls"] = tool_calls
            messages.append(msg)
        else:
            if not content.strip():
                continue
            messages.append({"role": role, "content": content})
    return messages


def _has_malformed_tool_call_error(messages: list[dict[str, Any]]) -> bool:
    """Return True if a transcript contains malformed tool-call parsing errors."""
    for msg in messages:
        if msg.get("role") != "tool":
            continue
        text = str(msg.get("content") or "").lower()
        if any(marker in text for marker in _MALFORMED_TOOL_MARKERS):
            return True
    return False


def _measure_messages_chars(messages: list[dict[str, Any]]) -> int:
    total = 0
    for msg in messages:
        total += len(str(msg.get("content") or ""))
        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if isinstance(tc, dict):
                    func = tc.get("function")
                    if isinstance(func, dict):
                        total += len(str(func.get("name") or ""))
                        total += len(str(func.get("arguments") or ""))
    return total


def _is_valid_sft_conversation(messages: list[dict[str, Any]]) -> bool:
    """Check that normalized messages form a trainable chat trajectory."""
    if len(messages) < 2:
        return False
    has_prompt = any(m.get("role") in {"user", "system"} and str(m.get("content") or "").strip() for m in messages)
    has_assistant = any(
        m.get("role") == "assistant"
        and (bool(str(m.get("content") or "").strip()) or bool(m.get("tool_calls")))
        for m in messages
    )
    return has_prompt and has_assistant


def _split_prompt_and_completion(
    messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a chat trajectory at the first assistant turn into `(prompt, completion)`."""
    first_assistant_idx: int | None = None
    for idx, msg in enumerate(messages):
        if msg.get("role") == "assistant":
            first_assistant_idx = idx
            break
    if first_assistant_idx is None or first_assistant_idx == 0:
        return [], []
    return messages[:first_assistant_idx], messages[first_assistant_idx:]


_OLDER_TOOL_PREVIEW_CHARS = 500
_PRESERVED_RECENT_TOOL_MESSAGES = 3


def _truncate_head_tail(text: str, max_chars: int) -> str:
    """Trim `text` to at most `max_chars` using a 60% head / 40% tail split."""
    if len(text) <= max_chars:
        return text
    placeholder = f"\n... [truncated {len(text)} chars for training] ...\n"
    if max_chars <= len(placeholder) + 20:
        return text[:max_chars]
    available = max_chars - len(placeholder)
    head_len = int(available * 0.6)
    tail_len = available - head_len
    omitted = len(text) - head_len - tail_len
    if omitted <= 0:
        return text
    marker = f"\n... [truncated {omitted} chars for training] ...\n"
    return (
        f"{text[:head_len]}{marker}{text[-tail_len:]}"
        if tail_len > 0
        else f"{text[:head_len]}{marker}"
    )


def _compact_messages_for_training(
    messages: list[dict[str, Any]],
    *,
    max_chars: int,
    max_tool_result_chars: int = 3_000,
) -> tuple[list[dict[str, Any]], bool]:
    """Deterministically compact oversized `tool` outputs while keeping supervision turns intact.

    NEVER truncates or alters `system`, `user`, or `assistant` messages (reasoning, `tool_calls`,
    and final structured JSON remain 100% intact for SFT/DPO supervision).

    Returns `(compacted_messages, was_compacted)`.
    """
    if not messages:
        return [], False

    # Return fresh message dicts so cached normalized transcripts are never mutated in place.
    compacted_msgs: list[dict[str, Any]] = [dict(msg) for msg in messages]
    was_compacted = False

    # Pass 1: Trim any individual `tool` role message exceeding `max_tool_result_chars`.
    for msg in compacted_msgs:
        if msg.get("role") != "tool":
            continue
        content = str(msg.get("content") or "")
        if len(content) > max_tool_result_chars:
            msg["content"] = _truncate_head_tail(content, max_tool_result_chars)
            was_compacted = True

    # Pass 2: If still above `max_chars`, shrink older `tool` messages to a concise 500-char
    # head/tail preview while preserving the last 3 `tool` messages at full `max_tool_result_chars`.
    if _measure_messages_chars(compacted_msgs) > max_chars:
        tool_indices = [i for i, msg in enumerate(compacted_msgs) if msg.get("role") == "tool"]
        if len(tool_indices) > _PRESERVED_RECENT_TOOL_MESSAGES:
            older_limit = min(_OLDER_TOOL_PREVIEW_CHARS, max_tool_result_chars)
            for idx in tool_indices[:-_PRESERVED_RECENT_TOOL_MESSAGES]:
                orig_content = str(messages[idx].get("content") or "")
                if len(orig_content) > older_limit:
                    compacted_msgs[idx]["content"] = _truncate_head_tail(orig_content, older_limit)
                    was_compacted = True

    return compacted_msgs, was_compacted


def _compact_dpo_pair_for_training(
    prompt_msgs: list[dict[str, Any]],
    chosen_msgs: list[dict[str, Any]],
    rejected_msgs: list[dict[str, Any]],
    *,
    max_dpo_chars: int,
    max_tool_result_chars: int,
    compact_tool_outputs: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Compact a DPO `(prompt, chosen, rejected)` triple against `max_dpo_chars`."""
    if not compact_tool_outputs:
        return prompt_msgs, chosen_msgs, rejected_msgs, False

    c_prompt, p_compacted = _compact_messages_for_training(
        prompt_msgs,
        max_chars=max_dpo_chars,
        max_tool_result_chars=max_tool_result_chars,
    )
    c_chosen, ch_compacted = _compact_messages_for_training(
        chosen_msgs,
        max_chars=max_dpo_chars,
        max_tool_result_chars=max_tool_result_chars,
    )
    c_rejected, r_compacted = _compact_messages_for_training(
        rejected_msgs,
        max_chars=max_dpo_chars,
        max_tool_result_chars=max_tool_result_chars,
    )
    was_compacted = p_compacted or ch_compacted or r_compacted

    prompt_chars = _measure_messages_chars(c_prompt)
    chosen_chars = _measure_messages_chars(c_chosen)
    rejected_chars = _measure_messages_chars(c_rejected)

    if prompt_chars + chosen_chars + rejected_chars > max_dpo_chars:
        rej_budget = max(1, max_dpo_chars - prompt_chars - chosen_chars)
        c_rejected, r_compacted_2 = _compact_messages_for_training(
            rejected_msgs,
            max_chars=rej_budget,
            max_tool_result_chars=max_tool_result_chars,
        )
        was_compacted = was_compacted or r_compacted_2
        rejected_chars = _measure_messages_chars(c_rejected)

    if prompt_chars + chosen_chars + rejected_chars > max_dpo_chars:
        ch_budget = max(1, max_dpo_chars - prompt_chars - rejected_chars)
        c_chosen, ch_compacted_2 = _compact_messages_for_training(
            chosen_msgs,
            max_chars=ch_budget,
            max_tool_result_chars=max_tool_result_chars,
        )
        was_compacted = was_compacted or ch_compacted_2

    return c_prompt, c_chosen, c_rejected, was_compacted


def _extract_chosen_completion(
    messages: list[dict[str, Any]],
    *,
    allow_assistant_only: bool = False,
) -> list[dict[str, Any]]:
    """Extract assistant completion turns for DPO `chosen`."""
    _, completion = _split_prompt_and_completion(messages)
    if completion:
        return completion
    if allow_assistant_only and messages and messages[0].get("role") == "assistant":
        has_valid_assistant = any(
            m.get("role") == "assistant"
            and (bool(str(m.get("content") or "").strip()) or bool(m.get("tool_calls")))
            for m in messages
        )
        if has_valid_assistant:
            return messages
    return []


def _pr_numbers_compatible(run_a: RunSummary, run_b: RunSummary) -> bool:
    """Return True if two runs for the same issue do not belong to different PR numbers."""
    if run_a.pr_number is not None and run_b.pr_number is not None:
        return run_a.pr_number == run_b.pr_number
    return True


def _find_merge_rejection_event(
    run_events: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return the last Merge Gate rejection event in `run_events`, if any."""
    for item in reversed(run_events):
        if (
            item.get("stage") == "merge"
            and str(item.get("decision") or "").strip().lower() in _REJECTION_DECISIONS
        ):
            return dict(item)
    return None


def _extract_structured_findings(structured_output: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Extract `(summary, findings)` from either direct or nested `verdict` structured_output."""
    verdict = structured_output.get("verdict")
    container = verdict if isinstance(verdict, dict) else structured_output
    summary = str(
        container.get("summary")
        or structured_output.get("summary")
        or container.get("rationale")
        or ""
    ).strip()
    raw_findings = container.get("findings")
    if not isinstance(raw_findings, list):
        raw_findings = structured_output.get("findings")
    findings: list[dict[str, Any]] = [
        dict(item) for item in (raw_findings or []) if isinstance(item, dict)
    ]
    return summary, findings


def _canonical_role_filter(roles: list[str]) -> set[str]:
    cleaned: set[str] = set()
    for raw in roles:
        for part in str(raw).split(","):
            val = part.strip().lower()
            if val:
                cleaned.add(normalize_lifecycle_stage(val))
    return cleaned


def _assign_issue_splits(
    group_keys: set[tuple[str, int]],
    *,
    eval_split: float,
    seed: int,
) -> dict[tuple[str, int], Literal["train", "eval"]]:
    """Deterministically assign each `(target_repo, issue_number)` to train or eval with zero leakage."""
    if not group_keys:
        return {}
    if eval_split <= 0.0 or len(group_keys) <= 1:
        return dict.fromkeys(group_keys, "train")

    def _digest(key: tuple[str, int]) -> str:
        payload = f"{seed}:{key[0]}:{key[1]}".encode()
        return hashlib.sha256(payload).hexdigest()

    ordered = sorted(group_keys, key=_digest)
    eval_count = max(1, round(len(ordered) * eval_split))
    eval_count = min(eval_count, len(ordered) - 1)
    assignments: dict[tuple[str, int], Literal["train", "eval"]] = {}
    for idx, key in enumerate(ordered):
        assignments[key] = "eval" if idx < eval_count else "train"
    return assignments


def _readiness_assessment(sft_count: int, dpo_count: int) -> tuple[str, str]:
    if sft_count >= 500 and dpo_count >= 100:
        return (
            "ready_sft_and_dpo",
            "Strong corpus (500+ SFT, 100+ DPO): ready for full SFT -> DPO specialization.",
        )
    if sft_count >= 200:
        dpo_note = (
            "DPO pairs ready for follow-on preference tuning."
            if dpo_count >= 30
            else f"Collect ~{max(0, 30 - dpo_count)} more DPO pairs for preference alignment."
        )
        return (
            "ready_sft",
            f"Ready for initial SFT fine-tuning ({sft_count} examples). {dpo_note}",
        )
    remaining = 200 - sft_count
    return (
        "collecting",
        f"Collecting trajectories ({sft_count}/200 SFT examples, {dpo_count} DPO pairs). "
        f"Accumulate ~{remaining} more verified examples before initial SFT distillation.",
    )


# ---------------------------------------------------------------------------
# Core Extraction Engine
# ---------------------------------------------------------------------------


def _load_runs_chronological(
    audit: AuditStore,
    *,
    target_repo: str | None,
    all_repos: bool,
) -> list[RunSummary]:
    """Load all audit runs ordered oldest -> newest (optionally filtered by repo)."""
    with audit._connect() as conn:  # noqa: SLF001
        if target_repo and not all_repos:
            rows = conn.execute(
                "SELECT * FROM runs WHERE lower(target_repo) = lower(?) "
                "ORDER BY started_at ASC, rowid ASC",
                (target_repo,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY started_at ASC, rowid ASC",
            ).fetchall()
    return [audit._row_to_run_summary(row) for row in rows]  # noqa: SLF001


class _ExtractedBundle(BaseModel):
    sft_records: list[dict[str, Any]] = Field(default_factory=list)
    dpo_records: list[dict[str, Any]] = Field(default_factory=list)
    stats: DatasetStats


def _extract_records(
    audit: AuditStore,
    options: DatasetExportOptions,
) -> _ExtractedBundle:
    """Extract candidate SFT trajectories and DPO preference pairs from `AuditStore`."""
    effective_repo = None if options.all_repos else (options.target_repo or None)
    runs = _load_runs_chronological(
        audit,
        target_repo=effective_repo,
        all_repos=options.all_repos,
    )
    role_filter = _canonical_role_filter(options.roles)
    skipped: Counter[str] = Counter()

    run_ids = [r.run_id for r in runs]
    raw_events_by_run = audit.get_role_events_for_runs(run_ids)

    # Pre-enrich and cache loaded artifacts per event id so we read each file at most once.
    enriched_by_run: dict[str, list[dict[str, Any]]] = {}
    artifact_cache: dict[int, dict[str, Any] | None] = {}
    norm_msgs_cache: dict[int, list[dict[str, Any]]] = {}

    for run in runs:
        enriched_list: list[dict[str, Any]] = []
        for raw_ev in raw_events_by_run.get(run.run_id, []):
            tier, eff_role = classify_role_event(
                str(raw_ev.get("role") or ""),
                str(raw_ev.get("model") or ""),
                transcript_path=str(raw_ev.get("transcript_path") or ""),
            )
            stage = normalize_lifecycle_stage(eff_role or str(raw_ev.get("role") or ""))
            ev = {
                **raw_ev,
                "tier": tier,
                "effective_role": eff_role or stage,
                "stage": stage,
                "uncached_tokens": max(
                    0,
                    int(raw_ev.get("prompt_tokens") or 0) - int(raw_ev.get("cached_tokens") or 0),
                )
                + max(0, int(raw_ev.get("completion_tokens") or 0)),
            }
            enriched_list.append(ev)
        enriched_by_run[run.run_id] = enriched_list

    def _get_artifact(ev: dict[str, Any]) -> dict[str, Any] | None:
        ev_id = int(ev["id"])
        if ev_id not in artifact_cache:
            artifact_cache[ev_id] = _load_event_artifact(audit, ev)
        return artifact_cache[ev_id]

    def _get_messages(ev: dict[str, Any]) -> list[dict[str, Any]]:
        ev_id = int(ev["id"])
        if ev_id not in norm_msgs_cache:
            art = _get_artifact(ev)
            raw_transcript = art.get("transcript") if isinstance(art, dict) else None
            norm_msgs_cache[ev_id] = _normalize_messages(
                raw_transcript,
                strip_compacted=options.strip_compacted,
            )
        return norm_msgs_cache[ev_id]

    def _event_step_key(ev: dict[str, Any]) -> str:
        art = _get_artifact(ev)
        so = art.get("structured_output") if isinstance(art, dict) else None
        if isinstance(so, dict):
            sid = str(so.get("build_step_id") or "").strip()
            if sid:
                return sid
        return ""

    sft_records: list[dict[str, Any]] = []
    dpo_records: list[dict[str, Any]] = []
    seen_issues: set[tuple[str, int]] = set()
    merged_runs_count = 0

    for run in runs:
        if run.final_status == StatusLabel.DONE:
            merged_runs_count += 1
        seen_issues.add((run.target_repo.lower(), run.issue_number))

    # ------------------------------------------------------------------
    # 1. SFT Trajectory Extraction
    # ------------------------------------------------------------------
    if options.format in {"sft", "both"}:
        for run in runs:
            is_merged = run.final_status == StatusLabel.DONE
            if options.only_merged and not is_merged:
                skipped["run_not_merged"] += 1
                continue
            if not options.only_merged and run.final_status == StatusLabel.IN_PROGRESS:
                skipped["run_in_progress"] += 1
                continue

            events = enriched_by_run.get(run.run_id, [])

            # Identify superseded build attempts within this run so SFT keeps only winning builds.
            last_passing_build_by_step: dict[str, int] = {}
            for ev in events:
                if ev["stage"] == "build" and str(ev.get("decision") or "").strip().lower() in _PASSING_BUILD_DECISIONS:
                    last_passing_build_by_step[_event_step_key(ev)] = int(ev["id"])

            for ev in events:
                stage = str(ev["stage"])
                ev_tier = str(ev["tier"])
                decision = str(ev.get("decision") or "").strip().lower()

                if ev_tier == "deterministic":
                    skipped["deterministic_event"] += 1
                    continue
                if role_filter and stage not in role_filter:
                    skipped["role_filtered"] += 1
                    continue
                if decision in _FAILING_OR_NON_WINNING_DECISIONS:
                    skipped["non_winning_decision"] += 1
                    continue
                if stage == "build":
                    step_key = _event_step_key(ev)
                    winning_id = last_passing_build_by_step.get(step_key)
                    if winning_id is not None and int(ev["id"]) != winning_id:
                        skipped["superseded_build_attempt"] += 1
                        continue

                art = _get_artifact(ev)
                if art is None:
                    skipped["missing_transcript"] += 1
                    continue
                messages = _get_messages(ev)
                if not _is_valid_sft_conversation(messages):
                    skipped["empty_or_invalid_transcript"] += 1
                    continue
                if options.skip_malformed_tool_calls and _has_malformed_tool_call_error(messages):
                    skipped["malformed_tool_call"] += 1
                    continue
                sft_compacted = False
                if options.compact_tool_outputs:
                    messages, sft_compacted = _compact_messages_for_training(
                        messages,
                        max_chars=options.max_chars_per_example,
                        max_tool_result_chars=options.max_tool_result_chars,
                    )
                char_count = _measure_messages_chars(messages)
                if char_count > options.max_chars_per_example:
                    skipped["exceeds_max_chars"] += 1
                    continue

                sft_records.append(
                    {
                        "messages": messages,
                        "metadata": {
                            "schema_version": DATASET_SCHEMA_VERSION,
                            "dataset_type": "sft",
                            "target_repo": run.target_repo,
                            "issue_number": run.issue_number,
                            "issue_title": run.issue_title,
                            "run_id": run.run_id,
                            "event_id": int(ev["id"]),
                            "iteration": int(ev.get("iteration") or 0),
                            "role": stage,
                            "tier": ev_tier,
                            "model": str(ev.get("model") or ""),
                            "decision": decision or "completed",
                            "final_status": run.final_status.value,
                            "turn_count": len(messages),
                            "char_count": char_count,
                            "compacted": sft_compacted,
                            "uncached_tokens": int(ev.get("uncached_tokens") or 0),
                            "created_at": str(ev.get("created_at") or ""),
                        },
                    }
                )

    # ------------------------------------------------------------------
    # 2. DPO Preference Pair Extraction (3 high-signal sources)
    # ------------------------------------------------------------------
    if options.format in {"dpo", "both"}:
        # Source A: Internal Rework Pairs (`pair_kind="build_rework"`)
        for run in runs:
            if options.only_merged and run.final_status != StatusLabel.DONE:
                continue
            if role_filter and "build" not in role_filter:
                continue
            events = enriched_by_run.get(run.run_id, [])
            attempt_indices = [
                idx
                for idx, ev in enumerate(events)
                if ev["stage"] in {"build", "fallback_unblock"} and ev["tier"] != "deterministic"
            ]
            if len(attempt_indices) < 2:
                continue

            for pos, b_idx in enumerate(attempt_indices[:-1]):
                bad_ev = events[b_idx]
                if bad_ev["stage"] != "build":
                    continue
                bad_step_key = _event_step_key(bad_ev)
                bad_dec = str(bad_ev.get("decision") or "").strip().lower()

                # Check whether this build attempt failed directly or was rejected by a gate before the next attempt.
                next_attempt_idx = attempt_indices[pos + 1]
                rejecting_gate = "build_verification" if bad_dec in _REJECTION_DECISIONS else ""
                if not rejecting_gate:
                    for mid_ev in events[b_idx + 1 : next_attempt_idx]:
                        mid_stage = str(mid_ev["stage"])
                        mid_dec = str(mid_ev.get("decision") or "").strip().lower()
                        if mid_stage in _INTERNAL_GATE_ROLES and mid_dec in _REJECTION_DECISIONS:
                            rejecting_gate = mid_stage
                            break
                if not rejecting_gate:
                    continue

                # Find the subsequent passing `build` or valid `fallback_unblock` event for the
                # same step key (or same run).
                good_ev: dict[str, Any] | None = None
                for later_idx in attempt_indices[pos + 1 :]:
                    cand = events[later_idx]
                    cand_dec = str(cand.get("decision") or "").strip().lower()
                    if cand_dec not in _PASSING_BUILD_DECISIONS:
                        continue
                    if bad_step_key and _event_step_key(cand) not in {bad_step_key, ""}:
                        continue
                    if cand["stage"] == "fallback_unblock":
                        cand_prompt, cand_comp = _split_prompt_and_completion(_get_messages(cand))
                        if not cand_prompt or not cand_comp:
                            continue
                    good_ev = cand
                if good_ev is None:
                    continue

                bad_msgs = _get_messages(bad_ev)
                good_msgs = _get_messages(good_ev)
                prompt_msgs, rejected_msgs = _split_prompt_and_completion(bad_msgs)
                chosen_msgs = _extract_chosen_completion(good_msgs)
                if not prompt_msgs or not rejected_msgs or not chosen_msgs:
                    skipped["dpo_missing_turns"] += 1
                    continue

                prompt_msgs, chosen_msgs, rejected_msgs, dpo_compacted = (
                    _compact_dpo_pair_for_training(
                        prompt_msgs,
                        chosen_msgs,
                        rejected_msgs,
                        max_dpo_chars=options.max_chars_per_dpo_example,
                        max_tool_result_chars=options.max_tool_result_chars,
                        compact_tool_outputs=options.compact_tool_outputs,
                    )
                )
                if chosen_msgs == rejected_msgs:
                    skipped["dpo_identical_pair"] += 1
                    continue

                total_chars = (
                    _measure_messages_chars(prompt_msgs)
                    + _measure_messages_chars(chosen_msgs)
                    + _measure_messages_chars(rejected_msgs)
                )
                if total_chars > options.max_chars_per_dpo_example:
                    skipped["exceeds_max_chars"] += 1
                    continue

                dpo_records.append(
                    {
                        "prompt": prompt_msgs,
                        "chosen": chosen_msgs,
                        "rejected": rejected_msgs,
                        "metadata": {
                            "schema_version": DATASET_SCHEMA_VERSION,
                            "dataset_type": "dpo",
                            "pair_kind": "build_rework",
                            "role": "build",
                            "target_repo": run.target_repo,
                            "issue_number": run.issue_number,
                            "issue_title": run.issue_title,
                            "run_id": run.run_id,
                            "rejecting_gate": rejecting_gate,
                            "rejected_event_id": int(bad_ev["id"]),
                            "chosen_event_id": int(good_ev["id"]),
                            "rejected_model": str(bad_ev.get("model") or ""),
                            "chosen_model": str(good_ev.get("model") or ""),
                            "chosen_tier": str(good_ev.get("tier") or ""),
                            "chosen_role": str(good_ev.get("stage") or ""),
                            "char_count": total_chars,
                            "compacted": dpo_compacted,
                        },
                    }
                )

        # Group runs chronologically by `(target_repo, issue_number)` for cross-run pairing
        # in both Source B (`merge_rework`) and Source C (`review_calibration`).
        runs_by_issue: dict[tuple[str, int], list[RunSummary]] = {}
        for run in runs:
            runs_by_issue.setdefault((run.target_repo.lower(), run.issue_number), []).append(run)

        def _find_passing_build_or_fallback(
            run_events: list[dict[str, Any]],
        ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
            fallback_candidate: tuple[dict[str, Any], list[dict[str, Any]]] | None = None
            for item in reversed(run_events):
                stage = str(item["stage"])
                if item["tier"] == "deterministic":
                    continue
                dec = str(item.get("decision") or "").strip().lower()
                if dec not in _PASSING_BUILD_DECISIONS:
                    continue
                if stage == "build":
                    if fallback_candidate is not None:
                        return fallback_candidate
                    return item, _extract_chosen_completion(_get_messages(item))
                if stage == "fallback_unblock" and fallback_candidate is None:
                    fb_msgs = _extract_chosen_completion(
                        _get_messages(item),
                        allow_assistant_only=True,
                    )
                    if fb_msgs:
                        fallback_candidate = (item, fb_msgs)
            if fallback_candidate is not None:
                return fallback_candidate
            return None, []

        # Source B: Merge-Gate Fix Pairs (`pair_kind="merge_rework"`)
        seen_merge_rework_pairs: set[tuple[int, int]] = set()
        for (_repo_key, _issue_num), issue_runs in runs_by_issue.items():
            if role_filter and "build" not in role_filter:
                continue
            if len(issue_runs) < 2:
                continue
            for idx, rej_run in enumerate(issue_runs[:-1]):
                rej_events = enriched_by_run.get(rej_run.run_id, [])
                merge_rej_ev = _find_merge_rejection_event(rej_events)
                if rej_run.final_status != StatusLabel.CHANGES_REQUESTED and merge_rej_ev is None:
                    continue

                # Pair with the next successful merged run (or ready-for-merge if include-unmerged).
                chosen_run: RunSummary | None = None
                chosen_run_idx: int | None = None
                for offset, cand_run in enumerate(issue_runs[idx + 1 :], start=idx + 1):
                    if not _pr_numbers_compatible(rej_run, cand_run):
                        continue
                    if cand_run.final_status == StatusLabel.DONE:
                        chosen_run = cand_run
                        chosen_run_idx = offset
                        break
                    if not options.only_merged and cand_run.final_status == StatusLabel.READY_FOR_MERGE:
                        chosen_run = cand_run
                        chosen_run_idx = offset
                        break
                if chosen_run is None or chosen_run_idx is None:
                    continue

                rej_build: dict[str, Any] | None = None
                rej_build_run: RunSummary = rej_run
                rej_builds = [
                    ev for ev in rej_events if ev["stage"] == "build" and ev["tier"] != "deterministic"
                ]
                if rej_builds:
                    rej_build = rej_builds[-1]
                else:
                    # Standalone Merge Gate run (`uat-*`): walk backward in `issue_runs[:idx]`
                    # for the same `(target_repo, issue_number)` (matching `pr_number` if set)
                    # to locate the immediately preceding `build` event.
                    for prev_run in reversed(issue_runs[:idx]):
                        if not _pr_numbers_compatible(rej_run, prev_run):
                            continue
                        prev_events = enriched_by_run.get(prev_run.run_id, [])
                        if (
                            prev_run.final_status == StatusLabel.CHANGES_REQUESTED
                            or _find_merge_rejection_event(prev_events) is not None
                        ):
                            break
                        prev_builds = [
                            ev
                            for ev in prev_events
                            if ev["stage"] == "build" and ev["tier"] != "deterministic"
                        ]
                        if prev_builds:
                            rej_build = prev_builds[-1]
                            rej_build_run = prev_run
                            break

                chosen_build_run: RunSummary = chosen_run
                chosen_build, chosen_msgs = _find_passing_build_or_fallback(
                    enriched_by_run.get(chosen_run.run_id, [])
                )
                if chosen_build is None:
                    # Standalone `uat-*` approval run (`DONE` without a build inside itself):
                    # walk backward in runs strictly after `rej_run` up to `chosen_run`.
                    for mid_run in reversed(issue_runs[idx + 1 : chosen_run_idx]):
                        if not _pr_numbers_compatible(chosen_run, mid_run):
                            continue
                        mid_events = enriched_by_run.get(mid_run.run_id, [])
                        if (
                            mid_run.final_status == StatusLabel.CHANGES_REQUESTED
                            or _find_merge_rejection_event(mid_events) is not None
                        ):
                            break
                        mid_build, mid_chosen_msgs = _find_passing_build_or_fallback(mid_events)
                        if mid_build is not None:
                            chosen_build = mid_build
                            chosen_msgs = mid_chosen_msgs
                            chosen_build_run = mid_run
                            break

                if rej_build is None or chosen_build is None:
                    skipped["dpo_missing_build_events"] += 1
                    continue

                pair_sig = (int(rej_build["id"]), int(chosen_build["id"]))
                if pair_sig in seen_merge_rework_pairs:
                    continue

                prompt_msgs, rejected_msgs = _split_prompt_and_completion(_get_messages(rej_build))
                if not prompt_msgs or not rejected_msgs or not chosen_msgs:
                    skipped["dpo_missing_turns"] += 1
                    continue

                prompt_msgs, chosen_msgs, rejected_msgs, dpo_compacted = (
                    _compact_dpo_pair_for_training(
                        prompt_msgs,
                        chosen_msgs,
                        rejected_msgs,
                        max_dpo_chars=options.max_chars_per_dpo_example,
                        max_tool_result_chars=options.max_tool_result_chars,
                        compact_tool_outputs=options.compact_tool_outputs,
                    )
                )
                if chosen_msgs == rejected_msgs:
                    skipped["dpo_identical_pair"] += 1
                    continue

                total_chars = (
                    _measure_messages_chars(prompt_msgs)
                    + _measure_messages_chars(chosen_msgs)
                    + _measure_messages_chars(rejected_msgs)
                )
                if total_chars > options.max_chars_per_dpo_example:
                    skipped["exceeds_max_chars"] += 1
                    continue

                seen_merge_rework_pairs.add(pair_sig)

                merge_summary = ""
                merge_findings: list[dict[str, Any]] = []
                if merge_rej_ev is not None:
                    m_art = _get_artifact(merge_rej_ev)
                    m_so = m_art.get("structured_output") if isinstance(m_art, dict) else None
                    if isinstance(m_so, dict):
                        merge_summary, merge_findings = _extract_structured_findings(m_so)

                dpo_records.append(
                    {
                        "prompt": prompt_msgs,
                        "chosen": chosen_msgs,
                        "rejected": rejected_msgs,
                        "metadata": {
                            "schema_version": DATASET_SCHEMA_VERSION,
                            "dataset_type": "dpo",
                            "pair_kind": "merge_rework",
                            "role": "build",
                            "target_repo": chosen_run.target_repo or rej_run.target_repo,
                            "issue_number": chosen_run.issue_number,
                            "issue_title": chosen_run.issue_title,
                            "rejected_run_id": rej_run.run_id,
                            "chosen_run_id": chosen_run.run_id,
                            "rejected_build_run_id": rej_build_run.run_id,
                            "chosen_build_run_id": chosen_build_run.run_id,
                            "rejected_event_id": int(rej_build["id"]),
                            "chosen_event_id": int(chosen_build["id"]),
                            "rejected_model": str(rej_build.get("model") or ""),
                            "chosen_model": str(chosen_build.get("model") or ""),
                            "chosen_tier": str(chosen_build.get("tier") or ""),
                            "chosen_role": str(chosen_build.get("stage") or ""),
                            "merge_rejection_summary": merge_summary,
                            "merge_findings": merge_findings,
                            "char_count": total_chars,
                            "compacted": dpo_compacted,
                        },
                    }
                )

        # Source C: Reviewer Calibration Pairs (`pair_kind="review_calibration"`)
        for (_repo_key, _issue_num), issue_runs in runs_by_issue.items():
            for run_idx, run in enumerate(issue_runs):
                events = enriched_by_run.get(run.run_id, [])
                frontier_rejections: list[tuple[int, dict[str, Any], str, list[dict[str, Any]]]] = []
                for idx, ev in enumerate(events):
                    stage = str(ev["stage"])
                    f_tier = str(ev["tier"])
                    dec = str(ev.get("decision") or "").strip().lower()
                    if f_tier != "frontier" or stage not in {"merge", "adversarial_security"}:
                        continue
                    if dec not in _REJECTION_DECISIONS:
                        continue
                    art = _get_artifact(ev)
                    so = art.get("structured_output") if isinstance(art, dict) else None
                    if not isinstance(so, dict):
                        continue
                    summary, findings = _extract_structured_findings(so)
                    high_sev = [
                        f
                        for f in findings
                        if str(f.get("severity") or "").strip().lower() in {"critical", "major", "high"}
                    ]
                    if not high_sev:
                        skipped["review_calibration_no_critical_major_findings"] += 1
                        continue
                    frontier_rejections.append((idx, ev, summary, high_sev))

                if not frontier_rejections:
                    continue

                for f_idx, f_ev, f_summary, high_sev_findings in frontier_rejections:
                    # Locate the most recent falsely-approving local `code_review` and/or
                    # `security_review` event from earlier in the same run OR from the immediately
                    # preceding build run (stopping at any prior Merge Gate rejection).
                    matched_local_reviews: dict[str, tuple[RunSummary, dict[str, Any]]] = {}
                    hit_prior_rejection = False
                    hit_same_run_build = False

                    for l_idx in range(f_idx - 1, -1, -1):
                        local_ev = events[l_idx]
                        l_stage = str(local_ev["stage"])
                        l_tier = str(local_ev["tier"])
                        l_dec = str(local_ev.get("decision") or "").strip().lower()
                        if (
                            l_tier == "frontier"
                            and l_stage in {"merge", "adversarial_security"}
                            and l_dec in _REJECTION_DECISIONS
                        ):
                            hit_prior_rejection = True
                            break
                        if (
                            l_tier == "local"
                            and l_stage in _LOCAL_REVIEWER_ROLES
                            and l_dec == "approve"
                            and l_stage not in matched_local_reviews
                        ):
                            matched_local_reviews[l_stage] = (run, local_ev)
                        if l_stage in {"build", "fallback_unblock"} and l_tier != "deterministic":
                            hit_same_run_build = True
                            break

                    if not hit_prior_rejection and not hit_same_run_build and not matched_local_reviews:
                        for prev_run in reversed(issue_runs[:run_idx]):
                            if not _pr_numbers_compatible(run, prev_run):
                                continue
                            prev_events = enriched_by_run.get(prev_run.run_id, [])
                            if (
                                prev_run.final_status == StatusLabel.CHANGES_REQUESTED
                                or _find_merge_rejection_event(prev_events) is not None
                            ):
                                break
                            hit_prev_boundary = False
                            for prev_ev in reversed(prev_events):
                                p_stage = str(prev_ev["stage"])
                                p_tier = str(prev_ev["tier"])
                                p_dec = str(prev_ev.get("decision") or "").strip().lower()
                                if (
                                    p_tier == "frontier"
                                    and p_stage in {"merge", "adversarial_security"}
                                    and p_dec in _REJECTION_DECISIONS
                                ):
                                    hit_prev_boundary = True
                                    break
                                if (
                                    p_tier == "local"
                                    and p_stage in _LOCAL_REVIEWER_ROLES
                                    and p_dec == "approve"
                                    and p_stage not in matched_local_reviews
                                ):
                                    matched_local_reviews[p_stage] = (prev_run, prev_ev)
                                if p_stage in {"build", "fallback_unblock"} and p_tier != "deterministic":
                                    hit_prev_boundary = True
                                    break
                            if hit_prev_boundary or matched_local_reviews:
                                break

                    for l_stage in ("code_review", "security_review"):
                        if l_stage not in matched_local_reviews:
                            continue
                        if role_filter and l_stage not in role_filter:
                            continue
                        local_run, local_ev = matched_local_reviews[l_stage]
                        local_msgs = _get_messages(local_ev)
                        prompt_msgs, rejected_msgs = _split_prompt_and_completion(local_msgs)
                        if not prompt_msgs or not rejected_msgs:
                            skipped["dpo_missing_turns"] += 1
                            continue

                        chosen_payload = {
                            "decision": "reject",
                            "summary": f_summary
                            or f"Rejected with {len(high_sev_findings)} critical/major finding(s).",
                            "findings": high_sev_findings,
                        }
                        cal_chosen_msgs: list[dict[str, Any]] = [
                            {
                                "role": "assistant",
                                "content": json.dumps(chosen_payload, indent=2, ensure_ascii=False),
                            }
                        ]
                        prompt_msgs, cal_chosen_msgs, rejected_msgs, dpo_compacted = (
                            _compact_dpo_pair_for_training(
                                prompt_msgs,
                                cal_chosen_msgs,
                                rejected_msgs,
                                max_dpo_chars=options.max_chars_per_dpo_example,
                                max_tool_result_chars=options.max_tool_result_chars,
                                compact_tool_outputs=options.compact_tool_outputs,
                            )
                        )
                        total_chars = (
                            _measure_messages_chars(prompt_msgs)
                            + _measure_messages_chars(cal_chosen_msgs)
                            + _measure_messages_chars(rejected_msgs)
                        )
                        if total_chars > options.max_chars_per_dpo_example:
                            skipped["exceeds_max_chars"] += 1
                            continue

                        dpo_records.append(
                            {
                                "prompt": prompt_msgs,
                                "chosen": cal_chosen_msgs,
                                "rejected": rejected_msgs,
                                "metadata": {
                                    "schema_version": DATASET_SCHEMA_VERSION,
                                    "dataset_type": "dpo",
                                    "pair_kind": "review_calibration",
                                    "role": l_stage,
                                    "target_repo": run.target_repo,
                                    "issue_number": run.issue_number,
                                    "issue_title": run.issue_title,
                                    "run_id": run.run_id,
                                    "local_run_id": local_run.run_id,
                                    "frontier_run_id": run.run_id,
                                    "local_event_id": int(local_ev["id"]),
                                    "frontier_event_id": int(f_ev["id"]),
                                    "local_model": str(local_ev.get("model") or ""),
                                    "frontier_role": str(f_ev["stage"]),
                                    "frontier_model": str(f_ev.get("model") or ""),
                                    "findings_count": len(high_sev_findings),
                                    "findings": high_sev_findings,
                                    "char_count": total_chars,
                                    "compacted": dpo_compacted,
                                },
                            }
                        )

    # ------------------------------------------------------------------
    # 3. Compute Summary Stats
    # ------------------------------------------------------------------
    sft_by_role: Counter[str] = Counter()
    sft_by_tier: Counter[str] = Counter()
    sft_by_model: Counter[str] = Counter()
    sft_by_repo: Counter[str] = Counter()
    sft_tokens_sum = 0
    sft_turns_sum = 0
    sft_chars_sum = 0
    compacted_sft_examples = 0
    for rec in sft_records:
        meta = rec["metadata"]
        sft_by_role[str(meta["role"])] += 1
        sft_by_tier[str(meta["tier"])] += 1
        sft_by_model[str(meta["model"])] += 1
        sft_by_repo[str(meta["target_repo"] or "unknown")] += 1
        sft_tokens_sum += int(meta.get("uncached_tokens") or 0)
        sft_turns_sum += int(meta.get("turn_count") or 0)
        sft_chars_sum += int(meta.get("char_count") or 0)
        if meta.get("compacted"):
            compacted_sft_examples += 1

    dpo_by_pair_kind: Counter[str] = Counter()
    dpo_by_role: Counter[str] = Counter()
    dpo_by_repo: Counter[str] = Counter()
    dpo_chars_sum = 0
    compacted_dpo_examples = 0
    for rec in dpo_records:
        meta = rec["metadata"]
        dpo_by_pair_kind[str(meta["pair_kind"])] += 1
        dpo_by_role[str(meta["role"])] += 1
        dpo_by_repo[str(meta["target_repo"] or "unknown")] += 1
        dpo_chars_sum += int(meta.get("char_count") or 0)
        if meta.get("compacted"):
            compacted_dpo_examples += 1

    sft_total = len(sft_records)
    dpo_total = len(dpo_records)
    readiness_status, readiness_guidance = _readiness_assessment(sft_total, dpo_total)

    stats = DatasetStats(
        target_repo=effective_repo,
        all_repos=options.all_repos,
        only_merged=options.only_merged,
        runs_scanned=len(runs),
        merged_runs=merged_runs_count,
        unique_issues=len(seen_issues),
        sft_total=sft_total,
        compacted_sft_examples=compacted_sft_examples,
        sft_by_role=dict(sorted(sft_by_role.items())),
        sft_by_tier=dict(sorted(sft_by_tier.items())),
        sft_by_model=dict(sorted(sft_by_model.items())),
        sft_by_repo=dict(sorted(sft_by_repo.items())),
        sft_avg_tokens=round(sft_tokens_sum / sft_total, 1) if sft_total else 0.0,
        sft_avg_turns=round(sft_turns_sum / sft_total, 2) if sft_total else 0.0,
        sft_avg_chars=round(sft_chars_sum / sft_total, 1) if sft_total else 0.0,
        dpo_total=dpo_total,
        compacted_dpo_examples=compacted_dpo_examples,
        dpo_by_pair_kind=dict(sorted(dpo_by_pair_kind.items())),
        dpo_by_role=dict(sorted(dpo_by_role.items())),
        dpo_by_repo=dict(sorted(dpo_by_repo.items())),
        dpo_avg_chars=round(dpo_chars_sum / dpo_total, 1) if dpo_total else 0.0,
        skipped_reasons=dict(sorted(skipped.items())),
        readiness_status=readiness_status,
        readiness_guidance=readiness_guidance,
    )
    return _ExtractedBundle(sft_records=sft_records, dpo_records=dpo_records, stats=stats)


def compute_dataset_stats(
    audit: AuditStore,
    options: DatasetExportOptions | None = None,
) -> DatasetStats:
    """Compute eligible SFT and DPO dataset statistics without writing files."""
    opts = options or DatasetExportOptions()
    return _extract_records(audit, opts).stats


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    lines = [json.dumps(rec, ensure_ascii=False) for rec in records]
    content = ("\n".join(lines) + "\n") if lines else ""
    path.write_text(content, encoding="utf-8")


def export_dataset(
    audit: AuditStore,
    output_dir: Path,
    options: DatasetExportOptions | None = None,
) -> DatasetExportResult:
    """Extract, redact, issue-group split, and write SFT/DPO JSONL datasets + `manifest.json`."""
    opts = options or DatasetExportOptions()
    bundle = _extract_records(audit, opts)

    out_path = Path(output_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    # Apply deterministic secret redaction across every exported record if enabled.
    redactions_applied = 0
    sft_final: list[dict[str, Any]] = []
    for rec in bundle.sft_records:
        if opts.redact_secrets:
            scrubbed, count = redact_secrets_recursive(rec)
            redactions_applied += count
            sft_final.append(scrubbed)
        else:
            sft_final.append(rec)

    dpo_final: list[dict[str, Any]] = []
    for rec in bundle.dpo_records:
        if opts.redact_secrets:
            scrubbed, count = redact_secrets_recursive(rec)
            redactions_applied += count
            dpo_final.append(scrubbed)
        else:
            dpo_final.append(rec)

    # Leak-free issue-grouped train/eval split shared across SFT and DPO.
    issue_groups: set[tuple[str, int]] = set()
    for rec in sft_final:
        meta = rec["metadata"]
        issue_groups.add((str(meta.get("target_repo") or "").lower(), int(meta["issue_number"])))
    for rec in dpo_final:
        meta = rec["metadata"]
        issue_groups.add((str(meta.get("target_repo") or "").lower(), int(meta["issue_number"])))

    split_map = _assign_issue_splits(issue_groups, eval_split=opts.eval_split, seed=opts.seed)

    sft_train: list[dict[str, Any]] = []
    sft_eval: list[dict[str, Any]] = []
    for rec in sft_final:
        meta = rec["metadata"]
        key = (str(meta.get("target_repo") or "").lower(), int(meta["issue_number"]))
        if split_map.get(key, "train") == "eval":
            sft_eval.append(rec)
        else:
            sft_train.append(rec)

    dpo_train: list[dict[str, Any]] = []
    dpo_eval: list[dict[str, Any]] = []
    for rec in dpo_final:
        meta = rec["metadata"]
        key = (str(meta.get("target_repo") or "").lower(), int(meta["issue_number"]))
        if split_map.get(key, "train") == "eval":
            dpo_eval.append(rec)
        else:
            dpo_train.append(rec)

    files_written: dict[str, str] = {}
    if opts.format in {"sft", "both"}:
        p_train = out_path / "sft_train.jsonl"
        p_eval = out_path / "sft_eval.jsonl"
        _write_jsonl(p_train, sft_train)
        _write_jsonl(p_eval, sft_eval)
        files_written["sft_train"] = str(p_train)
        files_written["sft_eval"] = str(p_eval)

    if opts.format in {"dpo", "both"}:
        p_dpo_train = out_path / "dpo_train.jsonl"
        p_dpo_eval = out_path / "dpo_eval.jsonl"
        _write_jsonl(p_dpo_train, dpo_train)
        _write_jsonl(p_dpo_eval, dpo_eval)
        files_written["dpo_train"] = str(p_dpo_train)
        files_written["dpo_eval"] = str(p_dpo_eval)

    train_issue_count = sum(1 for v in split_map.values() if v == "train")
    eval_issue_count = sum(1 for v in split_map.values() if v == "eval")

    manifest: dict[str, Any] = {
        "schema_version": DATASET_SCHEMA_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "format": opts.format,
        "options": opts.model_dump(),
        "redactions_applied": redactions_applied,
        "splits": {
            "total_issues": len(split_map),
            "train_issues": train_issue_count,
            "eval_issues": eval_issue_count,
            "sft_train": len(sft_train),
            "sft_eval": len(sft_eval),
            "dpo_train": len(dpo_train),
            "dpo_eval": len(dpo_eval),
        },
        "sft": {
            "total": bundle.stats.sft_total,
            "compacted": bundle.stats.compacted_sft_examples,
            "by_role": bundle.stats.sft_by_role,
            "by_tier": bundle.stats.sft_by_tier,
            "by_model": bundle.stats.sft_by_model,
            "by_repo": bundle.stats.sft_by_repo,
            "avg_tokens": bundle.stats.sft_avg_tokens,
            "avg_turns": bundle.stats.sft_avg_turns,
            "avg_chars": bundle.stats.sft_avg_chars,
        },
        "dpo": {
            "total": bundle.stats.dpo_total,
            "compacted": bundle.stats.compacted_dpo_examples,
            "by_pair_kind": bundle.stats.dpo_by_pair_kind,
            "by_role": bundle.stats.dpo_by_role,
            "by_repo": bundle.stats.dpo_by_repo,
            "avg_chars": bundle.stats.dpo_avg_chars,
        },
        "skipped_reasons": bundle.stats.skipped_reasons,
        "readiness": {
            "status": bundle.stats.readiness_status,
            "guidance": bundle.stats.readiness_guidance,
        },
        "files": {k: Path(v).name for k, v in files_written.items()},
    }

    manifest_path = out_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    files_written["manifest"] = str(manifest_path)

    return DatasetExportResult(
        output_dir=str(out_path),
        manifest_path=str(manifest_path),
        manifest=manifest,
        stats=bundle.stats,
        files_written=files_written,
        redactions_applied=redactions_applied,
    )
