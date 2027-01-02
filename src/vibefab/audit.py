"""Local SQLite + JSON audit store for runs, role transcripts, diffs, tokens, and costs."""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from vibefab.models import (
    RoleName,
    RunRouterDecisions,
    RunSummary,
    StatusLabel,
    ThroughputStats,
    TokenUsage,
)

if TYPE_CHECKING:
    from vibefab.system_audit import (
        SystemAuditReport,
    )

ExecutionTier = Literal["local", "frontier", "deterministic"]
ProvenanceBadge = Literal[
    "local_only",
    "frontier_planned",
    "frontier_merged",
    "frontier_unblocked",
    "frontier_rescoped",
    "frontier_security_audited",
]

FRONTIER_ROLES: frozenset[str] = frozenset(
    {
        "fallback_unblock",
        "adversarial_security",
        "adversarial_security_review",
        "merge",
        "external_uat",
        "rescope",
        "rescoper",
        "block_resolver",
        "resolve_block",
        "refinement",
        "system_audit",
    }
)

FRONTIER_MODEL_PREFIXES: tuple[str, ...] = (
    "antigravity/",
    "agy/",
    "claude/",
    "codex/",
    "command/",
    "mock/",
    "gemini-",
    "claude-",
)

DETERMINISTIC_MODEL_PREFIXES: tuple[str, ...] = (
    "deterministic-gate",
    "deterministic",
)


def _peek_fallback_summary(transcript_path: str) -> str:
    """Fast check for legacy `[Fallback Unblock` summary in a role event artifact."""
    if not transcript_path:
        return ""
    path = Path(transcript_path)
    if not path.is_file():
        return ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(8192)
    except OSError:
        return ""
    if "[Fallback Unblock" in head:
        return "[Fallback Unblock"
    return ""


def classify_role_event(
    role: str,
    model: str,
    *,
    summary: str = "",
    transcript_path: str = "",
) -> tuple[ExecutionTier, str]:
    """Classify a role event into `(tier, effective_role)` with legacy fallback compatibility."""
    role_lower = (role or "").strip().lower()
    model_lower = (model or "").strip().lower()

    if role_lower in {"publish", "publish_pr"}:
        return "deterministic", "publish"

    if model_lower.startswith(DETERMINISTIC_MODEL_PREFIXES):
        return "deterministic", role_lower

    # Backward compatibility: older SQLite rows recorded Fallback Unblock under `role="build"`
    # with frontier provider model prefixes or `[Fallback Unblock ...]` summaries.
    if role_lower in {"build", "developer"}:
        is_frontier_model = model_lower.startswith(FRONTIER_MODEL_PREFIXES)
        eff_summary = summary
        if not is_frontier_model and not eff_summary and transcript_path:
            eff_summary = _peek_fallback_summary(transcript_path)
        if is_frontier_model or eff_summary.strip().startswith("[Fallback Unblock"):
            return "frontier", RoleName.FALLBACK_UNBLOCK.value

    if role_lower in {"plan", "architect", "frontier_plan"} and (
        role_lower == "frontier_plan" or model_lower.startswith(FRONTIER_MODEL_PREFIXES)
    ):
        return "frontier", RoleName.PLAN.value

    if role_lower in {"security_review", "security_reviewer"} and model_lower.startswith(
        FRONTIER_MODEL_PREFIXES
    ):
        return "frontier", RoleName.ADVERSARIAL_SECURITY.value

    if role_lower in FRONTIER_ROLES or model_lower.startswith(FRONTIER_MODEL_PREFIXES):
        if role_lower in {"adversarial_security", "adversarial_security_review"}:
            return "frontier", RoleName.ADVERSARIAL_SECURITY.value
        if role_lower in {"merge", "external_uat"}:
            return "frontier", RoleName.MERGE.value
        if role_lower in {"rescope", "rescoper"}:
            return "frontier", RoleName.RESCOPER.value
        if role_lower in {"block_resolver", "resolve_block", "block_resolve"}:
            return "frontier", RoleName.BLOCK_RESOLVER.value
        return "frontier", role_lower

    return "local", role_lower


def event_uncached_tokens(event: dict[str, Any]) -> int:
    """Compute non-negative uncached tokens for a single role event record."""
    prompt = max(0, int(event.get("prompt_tokens") or 0))
    cached = max(0, int(event.get("cached_tokens") or 0))
    completion = max(0, int(event.get("completion_tokens") or 0))
    return max(0, prompt - cached) + completion


LOOPBACK_DECISIONS: frozenset[str] = frozenset(
    {
        "fail",
        "request_changes",
        "reject",
        "fallback_unblock",
        "rescope",
        "needs_rescope",
    }
)

_LIFECYCLE_STAGE_ALIASES: dict[str, str] = {
    "product_owner": "spec",
    "spec": "spec",
    "architect": "plan",
    "plan": "plan",
    "developer": "build",
    "build": "build",
    "build_verification": "build",
    "developer_verification": "build",
    "fallback_unblock": "fallback_unblock",
    "fallback": "fallback_unblock",
    "unblock": "fallback_unblock",
    "qa_tester": "test",
    "qa_gate": "test",
    "test": "test",
    "code_reviewer": "code_review",
    "code_review": "code_review",
    "security_reviewer": "security_review",
    "security_review": "security_review",
    "adversarial_security": "adversarial_security",
    "adversarial_security_review": "adversarial_security",
    "ux_ui_reviewer": "ux_ui_review",
    "ux_ui_review": "ux_ui_review",
    "review": "code_review",
    "specialist_reviewers": "code_review",
    "internal_uat": "accept",
    "accept": "accept",
    "publish_pr": "publish",
    "publish": "publish",
    "external_uat": "merge",
    "merge": "merge",
    "rescope": "rescoper",
    "rescoper": "rescoper",
    "block_resolver": "block_resolver",
    "resolve_block": "block_resolver",
}

_LIFECYCLE_STAGE_RANK: dict[str, int] = {
    "workspace_prep": 0,
    "spec": 1,
    "plan": 2,
    "build": 3,
    "fallback_unblock": 3,
    "test": 4,
    "code_review": 5,
    "security_review": 5,
    "adversarial_security": 5,
    "ux_ui_review": 5,
    "accept": 6,
    "publish": 7,
    "merge": 8,
    "rescoper": 9,
    "block_resolver": 10,
}


def normalize_lifecycle_stage(role: str) -> str:
    """Normalize canonical or legacy role/stage names for lifecycle visualization."""
    cleaned = (role or "").strip().lower()
    return _LIFECYCLE_STAGE_ALIASES.get(cleaned, cleaned or "unknown")


def _clean_one_line(text: str, max_len: int = 220) -> str:
    collapsed = " ".join(str(text or "").split()).strip()
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


def _count_findings_by_severity(findings: Any) -> dict[str, int]:
    counts: dict[str, int] = {"critical": 0, "major": 0, "minor": 0}
    if not isinstance(findings, list):
        return counts
    for item in findings:
        if not isinstance(item, dict):
            continue
        sev = str(item.get("severity") or "").strip().lower()
        if sev in counts:
            counts[sev] += 1
    return counts


def format_findings_counts(counts: dict[str, int]) -> str:
    parts: list[str] = []
    for key in ("critical", "major", "minor"):
        n = int(counts.get(key) or 0)
        if n > 0:
            parts.append(f"{n} {key}")
    if not parts:
        return ""
    total = sum(int(counts.get(k) or 0) for k in ("critical", "major", "minor"))
    noun = "finding" if total == 1 else "findings"
    return f"{', '.join(parts)} {noun}"


def extract_role_event_summary(
    transcript_path: str = "",
    *,
    structured_output: dict[str, Any] | None = None,
    decision: str = "",
) -> tuple[str, dict[str, int]]:
    """Extract a concise 1-line summary and finding severity counts without returning full transcripts."""
    so: dict[str, Any] = structured_output if isinstance(structured_output, dict) else {}
    if not so and transcript_path:
        path = Path(transcript_path)
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, dict) and isinstance(loaded.get("structured_output"), dict):
                    so = loaded["structured_output"]
            except (OSError, json.JSONDecodeError):
                so = {}

    raw_verdict = so.get("verdict")
    verdict: dict[str, Any] = raw_verdict if isinstance(raw_verdict, dict) else {}
    findings_raw = verdict.get("findings") if verdict.get("findings") else so.get("findings")
    finding_counts = _count_findings_by_severity(findings_raw)

    candidates: list[str] = []
    for container in (verdict, so):
        if not isinstance(container, dict):
            continue
        for key in ("summary", "plan_summary", "blocked_reason", "reason", "rationale", "feedback"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val)

    failures = so.get("failures")
    if isinstance(failures, list) and failures:
        first_fail = str(failures[0] or "").strip()
        if first_fail:
            candidates.append(first_fail)

    if isinstance(findings_raw, list) and findings_raw:
        first_finding = findings_raw[0]
        if isinstance(first_finding, dict):
            sev = str(first_finding.get("severity") or "").strip()
            msg = str(first_finding.get("message") or "").strip()
            loc = str(first_finding.get("file") or "").strip()
            if msg:
                prefix = f"[{sev}] " if sev else ""
                loc_part = f" ({loc})" if loc else ""
                candidates.append(f"{prefix}{msg}{loc_part}")

    summary = _clean_one_line(candidates[0]) if candidates else ""
    if not summary and any(finding_counts.values()):
        summary = format_findings_counts(finding_counts)
    if not summary and decision:
        summary = f"Decision: {decision}"
    return summary, finding_counts


def build_lifecycle_steps(
    events: list[dict[str, Any]],
    *,
    load_artifacts: bool = True,
) -> list[dict[str, Any]]:
    """Convert ordered role events into enriched lifecycle steps with loopback annotations."""
    raw_steps: list[dict[str, Any]] = []
    for idx, ev in enumerate(events, start=1):
        so = ev.get("structured_output") if isinstance(ev.get("structured_output"), dict) else None
        tpath = str(ev.get("transcript_path") or "") if load_artifacts else ""
        explicit_summary = str(ev.get("summary") or "").strip()
        extracted_summary, finding_counts = extract_role_event_summary(
            tpath,
            structured_output=so,
            decision=str(ev.get("decision") or ""),
        )
        summary = _clean_one_line(explicit_summary) if explicit_summary else extracted_summary

        role = str(ev.get("role") or "").strip()
        model = str(ev.get("model") or "").strip()
        tier, effective_role = classify_role_event(
            role,
            model,
            summary=summary,
            transcript_path=tpath,
        )
        stage = normalize_lifecycle_stage(effective_role or role)
        ev_id = ev.get("id")
        if ev_id is None:
            ev_id = ev.get("event_id")
        iteration = int(ev.get("iteration") or idx)
        uncached = (
            int(ev["uncached_tokens"])
            if ev.get("uncached_tokens") is not None
            else event_uncached_tokens(ev)
        )
        raw_steps.append(
            {
                "event_id": int(ev_id) if ev_id is not None else None,
                "iteration": iteration,
                "role": role or stage,
                "effective_role": effective_role or stage,
                "stage": stage,
                "tier": tier,
                "model": model,
                "decision": str(ev.get("decision") or ""),
                "summary": summary,
                "findings_counts": finding_counts,
                "created_at": str(ev.get("created_at") or ev.get("timestamp") or ""),
                "uncached_tokens": max(0, uncached),
                "estimated_cost_usd": round(max(0.0, float(ev.get("estimated_cost_usd") or 0.0)), 6),
                "is_live": bool(ev.get("is_live", False)),
                "triggered_loopback": False,
                "loopback_target": None,
                "attempt_cycle": 1,
            }
        )

    # Annotate loopbacks and attempt cycles in a single forward pass with lookahead.
    attempt_cycle = 1
    cycle_had_internal_loopback = False
    for i, step in enumerate(raw_steps):
        stage = str(step["stage"])
        rank = _LIFECYCLE_STAGE_RANK.get(stage, 3)

        if i > 0:
            prev_stage = str(raw_steps[i - 1]["stage"])
            prev_rank = _LIFECYCLE_STAGE_RANK.get(prev_stage, 3)
            went_backward = rank < prev_rank and stage in {"plan", "build", "fallback_unblock"}
            restarted_after_loop = cycle_had_internal_loopback and stage in {
                "plan",
                "build",
                "fallback_unblock",
            }
            if went_backward or restarted_after_loop:
                attempt_cycle += 1
                cycle_had_internal_loopback = False

        step["attempt_cycle"] = attempt_cycle

        dec_lower = str(step["decision"] or "").strip().lower()
        if dec_lower in LOOPBACK_DECISIONS:
            step["triggered_loopback"] = True
            target: str | None = None
            if stage == "merge" and dec_lower == "request_changes":
                target = "plan"
            elif dec_lower in {"rescope", "needs_rescope"}:
                target = "rescoper"
            else:
                # Look ahead to find the stage this rejection routed back to within the run.
                for nxt in raw_steps[i + 1 :]:
                    nxt_stage = str(nxt["stage"])
                    nxt_rank = _LIFECYCLE_STAGE_RANK.get(nxt_stage, 3)
                    if nxt_stage == "plan":
                        target = "plan"
                        break
                    if nxt_stage in {"build", "fallback_unblock"}:
                        target = "build"
                        break
                    if nxt_rank < rank:
                        target = nxt_stage
                        break
                if target is None:
                    target = "build"
                cycle_had_internal_loopback = True
            step["loopback_target"] = target

    return raw_steps


def compute_run_provenance(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute per-run Local vs. Frontier provenance metrics and badge from role events."""
    local_calls = 0
    frontier_calls = 0
    deterministic_calls = 0
    frontier_by_purpose: dict[str, int] = {
        "plan": 0,
        "fallback_unblock": 0,
        "adversarial_security": 0,
        "merge": 0,
        "rescope": 0,
    }
    block_resolver_calls = 0
    local_uncached_tokens = 0
    frontier_uncached_tokens = 0
    local_total_tokens = 0
    frontier_total_tokens = 0
    local_cost_usd = 0.0
    frontier_cost_usd = 0.0
    local_models: list[str] = []
    frontier_models: list[str] = []

    for ev in events:
        model = str(ev.get("model") or "").strip()
        role = str(ev.get("role") or "").strip()
        structured = ev.get("structured_output")
        summary = str(
            ev.get("summary")
            or (structured.get("summary") if isinstance(structured, dict) else "")
            or ""
        )
        tier, effective_role = classify_role_event(
            role,
            model,
            summary=summary,
            transcript_path=str(ev.get("transcript_path") or ""),
        )
        uncached = event_uncached_tokens(ev)
        total = max(0, int(ev.get("prompt_tokens") or 0)) + max(
            0, int(ev.get("completion_tokens") or 0)
        )
        cost = max(0.0, float(ev.get("estimated_cost_usd") or 0.0))

        if tier == "deterministic":
            deterministic_calls += 1
        elif tier == "frontier":
            frontier_calls += 1
            frontier_uncached_tokens += uncached
            frontier_total_tokens += total
            frontier_cost_usd += cost
            if model and model not in frontier_models:
                frontier_models.append(model)
            if effective_role in {RoleName.PLAN.value, "architect", "frontier_plan"}:
                frontier_by_purpose["plan"] += 1
            elif effective_role == RoleName.FALLBACK_UNBLOCK.value:
                frontier_by_purpose["fallback_unblock"] += 1
            elif effective_role in {RoleName.BLOCK_RESOLVER.value, "resolve_block"}:
                block_resolver_calls += 1
            elif effective_role in {
                RoleName.ADVERSARIAL_SECURITY.value,
                "adversarial_security_review",
            }:
                frontier_by_purpose["adversarial_security"] += 1
            elif effective_role in {RoleName.MERGE.value, "external_uat"}:
                frontier_by_purpose["merge"] += 1
            elif effective_role in {RoleName.RESCOPER.value, "rescope"}:
                frontier_by_purpose["rescope"] += 1
        else:
            local_calls += 1
            local_uncached_tokens += uncached
            local_total_tokens += total
            local_cost_usd += cost
            if model and model not in local_models:
                local_models.append(model)

    if block_resolver_calls > 0:
        frontier_by_purpose["block_resolver"] = block_resolver_calls

    total_uncached = local_uncached_tokens + frontier_uncached_tokens
    total_llm_calls = local_calls + frontier_calls
    if total_uncached > 0:
        frontier_share_pct = round((frontier_uncached_tokens / total_uncached) * 100.0, 1)
        local_share_pct = round(100.0 - frontier_share_pct, 1)
    elif total_llm_calls > 0:
        frontier_share_pct = round((frontier_calls / total_llm_calls) * 100.0, 1)
        local_share_pct = round(100.0 - frontier_share_pct, 1)
    else:
        frontier_share_pct = 0.0
        local_share_pct = 0.0

    used_frontier_plan = frontier_by_purpose["plan"] > 0
    used_fallback_unblock = frontier_by_purpose["fallback_unblock"] > 0
    used_block_resolver = block_resolver_calls > 0
    used_adversarial_security = frontier_by_purpose["adversarial_security"] > 0
    used_frontier_merge = frontier_by_purpose["merge"] > 0
    used_frontier_rescope = frontier_by_purpose["rescope"] > 0

    if used_fallback_unblock or used_block_resolver:
        badge: ProvenanceBadge = "frontier_unblocked"
    elif used_frontier_rescope:
        badge = "frontier_rescoped"
    elif used_adversarial_security and not used_frontier_merge:
        badge = "frontier_security_audited"
    elif used_frontier_merge:
        badge = "frontier_merged"
    elif used_frontier_plan:
        badge = "frontier_planned"
    elif frontier_calls > 0:
        badge = "frontier_merged"
    else:
        badge = "local_only"

    return {
        "local_calls": local_calls,
        "frontier_calls": frontier_calls,
        "deterministic_calls": deterministic_calls,
        "frontier_calls_by_purpose": frontier_by_purpose,
        "local_uncached_tokens": local_uncached_tokens,
        "frontier_uncached_tokens": frontier_uncached_tokens,
        "local_total_tokens": local_total_tokens,
        "frontier_total_tokens": frontier_total_tokens,
        "local_cost_usd": round(local_cost_usd, 6),
        "frontier_cost_usd": round(frontier_cost_usd, 6),
        "local_share_pct": local_share_pct,
        "frontier_share_pct": frontier_share_pct,
        "used_frontier_plan": used_frontier_plan,
        "used_fallback_unblock": used_fallback_unblock,
        "used_block_resolver": used_block_resolver,
        "used_adversarial_security": used_adversarial_security,
        "used_frontier_merge": used_frontier_merge,
        "used_frontier_rescope": used_frontier_rescope,
        "local_models": local_models,
        "frontier_models": frontier_models,
        "badge": badge,
    }


def aggregate_provenance_summaries(provenances: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate per-run provenance payloads into a repo/window audit summary."""
    total_runs = len(provenances)
    local_only_runs = 0
    frontier_planned_runs = 0
    fallback_unblocked_runs = 0
    block_resolved_runs = 0
    adversarial_security_runs = 0
    frontier_merged_runs = 0
    frontier_rescoped_runs = 0
    local_calls = 0
    frontier_calls = 0
    deterministic_calls = 0
    frontier_by_purpose: dict[str, int] = {
        "plan": 0,
        "fallback_unblock": 0,
        "adversarial_security": 0,
        "merge": 0,
        "rescope": 0,
    }
    agg_block_resolver_calls = 0
    local_uncached_tokens = 0
    frontier_uncached_tokens = 0

    for prov in provenances:
        if prov.get("badge") == "local_only":
            local_only_runs += 1
        if prov.get("used_frontier_plan"):
            frontier_planned_runs += 1
        if prov.get("used_fallback_unblock"):
            fallback_unblocked_runs += 1
        if prov.get("used_block_resolver"):
            block_resolved_runs += 1
        if prov.get("used_adversarial_security"):
            adversarial_security_runs += 1
        if prov.get("used_frontier_merge"):
            frontier_merged_runs += 1
        if prov.get("used_frontier_rescope"):
            frontier_rescoped_runs += 1

        local_calls += int(prov.get("local_calls") or 0)
        frontier_calls += int(prov.get("frontier_calls") or 0)
        deterministic_calls += int(prov.get("deterministic_calls") or 0)
        by_purpose = prov.get("frontier_calls_by_purpose") or {}
        for key in (
            "plan",
            "fallback_unblock",
            "adversarial_security",
            "merge",
            "rescope",
        ):
            frontier_by_purpose[key] += int(by_purpose.get(key) or 0)
        agg_block_resolver_calls += int(by_purpose.get("block_resolver") or 0)
        local_uncached_tokens += int(prov.get("local_uncached_tokens") or 0)
        frontier_uncached_tokens += int(prov.get("frontier_uncached_tokens") or 0)

    if agg_block_resolver_calls > 0:
        frontier_by_purpose["block_resolver"] = agg_block_resolver_calls

    total_uncached = local_uncached_tokens + frontier_uncached_tokens
    total_llm_calls = local_calls + frontier_calls
    if total_uncached > 0:
        frontier_share_pct = round((frontier_uncached_tokens / total_uncached) * 100.0, 1)
        local_share_pct = round(100.0 - frontier_share_pct, 1)
    elif total_llm_calls > 0:
        frontier_share_pct = round((frontier_calls / total_llm_calls) * 100.0, 1)
        local_share_pct = round(100.0 - frontier_share_pct, 1)
    else:
        frontier_share_pct = 0.0
        local_share_pct = 0.0

    local_only_pct = round((local_only_runs / total_runs) * 100.0, 1) if total_runs > 0 else 0.0

    return {
        "total_runs": total_runs,
        "local_only_runs": local_only_runs,
        "frontier_planned_runs": frontier_planned_runs,
        "fallback_unblocked_runs": fallback_unblocked_runs,
        "block_resolved_runs": block_resolved_runs,
        "adversarial_security_runs": adversarial_security_runs,
        "frontier_merged_runs": frontier_merged_runs,
        "frontier_rescoped_runs": frontier_rescoped_runs,
        "local_calls": local_calls,
        "frontier_calls": frontier_calls,
        "deterministic_calls": deterministic_calls,
        "frontier_calls_by_purpose": frontier_by_purpose,
        "local_uncached_tokens": local_uncached_tokens,
        "frontier_uncached_tokens": frontier_uncached_tokens,
        "local_share_pct": local_share_pct,
        "frontier_share_pct": frontier_share_pct,
        "local_only_pct": local_only_pct,
    }


class AuditStore:
    """Persists factory run summaries in SQLite and full role transcripts/diffs on disk."""

    def __init__(
        self,
        db_path: Path,
        artifacts_dir: Path,
        system_audits_dir: Path | None = None,
    ) -> None:
        self.db_path = db_path
        self.artifacts_dir = artifacts_dir
        self.system_audits_dir = system_audits_dir or (self.db_path.parent / "system-audits")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.system_audits_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    target_repo TEXT NOT NULL DEFAULT '',
                    issue_number INTEGER NOT NULL,
                    issue_title TEXT NOT NULL,
                    is_rework INTEGER NOT NULL,
                    branch_name TEXT NOT NULL DEFAULT '',
                    pr_number INTEGER,
                    pr_url TEXT NOT NULL DEFAULT '',
                    final_status TEXT NOT NULL,
                    rework_cycles INTEGER NOT NULL DEFAULT 0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                    avg_tokens_per_second REAL NOT NULL DEFAULT 0.0,
                    max_tokens_per_second REAL NOT NULL DEFAULT 0.0,
                    generation_seconds REAL NOT NULL DEFAULT 0.0,
                    timed_completion_tokens INTEGER NOT NULL DEFAULT 0,
                    tps_samples INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS role_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    model TEXT NOT NULL,
                    iteration INTEGER NOT NULL,
                    decision TEXT NOT NULL DEFAULT '',
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                    transcript_path TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES runs(run_id)
                );

                CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'urgent',
                    target_repo TEXT NOT NULL DEFAULT '',
                    issue_number INTEGER,
                    issue_title TEXT NOT NULL DEFAULT '',
                    run_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    issue_url TEXT NOT NULL DEFAULT '',
                    pr_url TEXT NOT NULL DEFAULT '',
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    acknowledged_at TEXT NOT NULL DEFAULT '',
                    delivery_results_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_notifications_created
                    ON notifications(id DESC);
                CREATE INDEX IF NOT EXISTS idx_notifications_ack
                    ON notifications(acknowledged, id DESC);

                CREATE TABLE IF NOT EXISTS system_audits (
                    audit_id TEXT PRIMARY KEY,
                    target_repo TEXT NOT NULL DEFAULT '',
                    commit_sha TEXT NOT NULL DEFAULT '',
                    merged_prs_since_last_audit INTEGER NOT NULL DEFAULT 0,
                    trigger TEXT NOT NULL DEFAULT 'manual',
                    overall_grade TEXT NOT NULL DEFAULT 'N/A',
                    executive_summary TEXT NOT NULL DEFAULT '',
                    scorecards_json TEXT NOT NULL DEFAULT '[]',
                    findings_json TEXT NOT NULL DEFAULT '[]',
                    model TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT '',
                    effort TEXT NOT NULL DEFAULT '',
                    focus_components_json TEXT NOT NULL DEFAULT '[]',
                    skill_used TEXT NOT NULL DEFAULT '',
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                    created_at TEXT NOT NULL,
                    duration_seconds REAL NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL DEFAULT 'running',
                    error TEXT NOT NULL DEFAULT '',
                    artifact_path TEXT NOT NULL DEFAULT '',
                    auto_remediation_json TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_system_audits_repo_created
                    ON system_audits(target_repo, created_at DESC);

                CREATE TABLE IF NOT EXISTS human_summaries (
                    cache_key TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    prompt_version TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL,
                    bullets_json TEXT NOT NULL DEFAULT '[]',
                    source_chars INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                """
            )
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
            migrations = (
                ("target_repo", "TEXT NOT NULL DEFAULT ''"),
                ("sandbox_backend", "TEXT NOT NULL DEFAULT 'worktree'"),
                ("sandbox_services_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("avg_tokens_per_second", "REAL NOT NULL DEFAULT 0.0"),
                ("max_tokens_per_second", "REAL NOT NULL DEFAULT 0.0"),
                ("generation_seconds", "REAL NOT NULL DEFAULT 0.0"),
                ("timed_completion_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("tps_samples", "INTEGER NOT NULL DEFAULT 0"),
                ("router_decisions_json", "TEXT NOT NULL DEFAULT ''"),
                ("sandbox_tooling_gaps_json", "TEXT NOT NULL DEFAULT '[]'"),
            )
            for col_name, col_def in migrations:
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE runs ADD COLUMN {col_name} {col_def}")
            sa_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(system_audits)").fetchall()
            }
            if "auto_remediation_json" not in sa_cols:
                conn.execute(
                    "ALTER TABLE system_audits ADD COLUMN auto_remediation_json TEXT NOT NULL DEFAULT ''"
                )

    def start_run(
        self,
        run_id: str,
        issue_number: int,
        issue_title: str,
        is_rework: bool,
        branch_name: str,
        target_repo: str = "",
        sandbox_backend: str = "worktree",
        sandbox_services: list[str] | None = None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        services_json = json.dumps(list(sandbox_services or []))
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs (
                    run_id, target_repo, issue_number, issue_title, is_rework, branch_name,
                    final_status, sandbox_backend, sandbox_services_json, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
                """,
                (
                    run_id,
                    target_repo,
                    issue_number,
                    issue_title,
                    1 if is_rework else 0,
                    branch_name,
                    StatusLabel.IN_PROGRESS.value,
                    sandbox_backend or "worktree",
                    services_json,
                    now,
                ),
            )

    def record_role_event(
        self,
        run_id: str,
        role: RoleName,
        model: str,
        iteration: int,
        decision: str,
        usage: TokenUsage,
        transcript: list[dict[str, Any]],
        structured_output: dict[str, Any],
    ) -> Path:
        run_dir = self.artifacts_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(UTC).isoformat()
        filename = f"{iteration:02d}_{role.value}.json"
        transcript_path = run_dir / filename
        payload = {
            "run_id": run_id,
            "role": role.value,
            "model": model,
            "iteration": iteration,
            "decision": decision,
            "usage": usage.model_dump(),
            "structured_output": structured_output,
            "transcript": transcript,
            "created_at": timestamp,
        }
        transcript_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO role_events (
                    run_id, role, model, iteration, decision,
                    prompt_tokens, cached_tokens, completion_tokens,
                    estimated_cost_usd, transcript_path, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    role.value,
                    model,
                    iteration,
                    decision,
                    usage.prompt_tokens,
                    usage.cached_tokens,
                    usage.completion_tokens,
                    usage.estimated_cost_usd,
                    str(transcript_path),
                    timestamp,
                ),
            )
        return transcript_path

    def save_diff_artifact(self, run_id: str, diff_text: str) -> Path:
        run_dir = self.artifacts_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        diff_path = run_dir / "final.diff"
        diff_path.write_text(diff_text, encoding="utf-8")
        return diff_path

    def finish_run(self, summary: RunSummary) -> None:
        router_json = (
            json.dumps(summary.router_decisions.model_dump())
            if summary.router_decisions is not None
            else ""
        )
        gaps_json = json.dumps(list(summary.sandbox_tooling_gaps))
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET target_repo = CASE WHEN ? != '' THEN ? ELSE target_repo END,
                    branch_name = ?,
                    pr_number = ?,
                    pr_url = ?,
                    final_status = ?,
                    rework_cycles = ?,
                    prompt_tokens = ?,
                    cached_tokens = ?,
                    completion_tokens = ?,
                    estimated_cost_usd = ?,
                    avg_tokens_per_second = ?,
                    max_tokens_per_second = ?,
                    generation_seconds = ?,
                    timed_completion_tokens = ?,
                    tps_samples = ?,
                    reason = ?,
                    sandbox_backend = ?,
                    sandbox_services_json = ?,
                    sandbox_tooling_gaps_json = ?,
                    router_decisions_json = CASE WHEN ? != '' THEN ? ELSE router_decisions_json END,
                    started_at = ?,
                    finished_at = ?
                WHERE run_id = ?
                """,
                (
                    summary.target_repo,
                    summary.target_repo,
                    summary.branch_name,
                    summary.pr_number,
                    summary.pr_url,
                    summary.final_status.value,
                    summary.rework_cycles,
                    summary.usage.prompt_tokens,
                    summary.usage.cached_tokens,
                    summary.usage.completion_tokens,
                    summary.usage.estimated_cost_usd,
                    summary.throughput.avg_tokens_per_second,
                    summary.throughput.max_tokens_per_second,
                    summary.throughput.generation_seconds,
                    summary.throughput.timed_completion_tokens,
                    summary.throughput.samples,
                    summary.reason,
                    summary.sandbox_backend or "worktree",
                    json.dumps(list(summary.sandbox_services)),
                    gaps_json,
                    router_json,
                    router_json,
                    summary.started_at,
                    summary.finished_at,
                    summary.run_id,
                ),
            )

    @staticmethod
    def _row_to_run_summary(row: sqlite3.Row) -> RunSummary:
        keys = row.keys()
        raw_services: list[str] = []
        if "sandbox_services_json" in keys and row["sandbox_services_json"]:
            try:
                loaded = json.loads(row["sandbox_services_json"])
                if isinstance(loaded, list):
                    raw_services = [str(item) for item in loaded if str(item).strip()]
            except (TypeError, ValueError):
                raw_services = []
        raw_gaps: list[dict[str, Any]] = []
        if "sandbox_tooling_gaps_json" in keys and row["sandbox_tooling_gaps_json"]:
            try:
                loaded_gaps = json.loads(row["sandbox_tooling_gaps_json"])
                if isinstance(loaded_gaps, list):
                    raw_gaps = [item for item in loaded_gaps if isinstance(item, dict)]
            except (TypeError, ValueError):
                raw_gaps = []
        router_decisions: RunRouterDecisions | None = None
        if "router_decisions_json" in keys and row["router_decisions_json"]:
            try:
                loaded_rd = json.loads(row["router_decisions_json"])
                if isinstance(loaded_rd, dict):
                    router_decisions = RunRouterDecisions.model_validate(loaded_rd)
            except Exception:  # noqa: BLE001
                router_decisions = None
        return RunSummary(
            run_id=row["run_id"],
            target_repo=row["target_repo"] if "target_repo" in keys else "",
            issue_number=row["issue_number"],
            issue_title=row["issue_title"],
            is_rework=bool(row["is_rework"]),
            final_status=StatusLabel.from_value(row["final_status"]),
            branch_name=row["branch_name"],
            pr_number=row["pr_number"],
            pr_url=row["pr_url"],
            rework_cycles=row["rework_cycles"],
            usage=TokenUsage(
                prompt_tokens=row["prompt_tokens"],
                cached_tokens=row["cached_tokens"],
                completion_tokens=row["completion_tokens"],
                estimated_cost_usd=row["estimated_cost_usd"],
            ),
            throughput=ThroughputStats(
                avg_tokens_per_second=float(row["avg_tokens_per_second"])
                if "avg_tokens_per_second" in keys
                else 0.0,
                max_tokens_per_second=float(row["max_tokens_per_second"])
                if "max_tokens_per_second" in keys
                else 0.0,
                generation_seconds=float(row["generation_seconds"])
                if "generation_seconds" in keys
                else 0.0,
                timed_completion_tokens=int(row["timed_completion_tokens"])
                if "timed_completion_tokens" in keys
                else 0,
                samples=int(row["tps_samples"]) if "tps_samples" in keys else 0,
            ),
            reason=row["reason"],
            sandbox_backend=(
                row["sandbox_backend"] if "sandbox_backend" in keys and row["sandbox_backend"] else "worktree"
            ),
            sandbox_services=raw_services,
            sandbox_tooling_gaps=raw_gaps,
            router_decisions=router_decisions,
            started_at=row["started_at"],
            finished_at=row["finished_at"],
        )

    @staticmethod
    def aggregate_throughput(runs: list[RunSummary]) -> dict[str, Any] | None:
        """Aggregate avg/max tokens/sec across a list of runs (ordered newest-first)."""
        timed = [
            r
            for r in runs
            if r.throughput.samples > 0
            or r.throughput.avg_tokens_per_second > 0
            or r.throughput.max_tokens_per_second > 0
        ]
        if not timed:
            return None
        total_gen = sum(max(0.0, r.throughput.generation_seconds) for r in timed)
        total_comp = sum(max(0, r.throughput.timed_completion_tokens) for r in timed)
        max_tps = max(r.throughput.max_tokens_per_second for r in timed)
        if total_gen > 0 and total_comp > 0:
            avg_tps = round(total_comp / total_gen, 2)
        else:
            pos_avgs = [
                r.throughput.avg_tokens_per_second
                for r in timed
                if r.throughput.avg_tokens_per_second > 0
            ]
            avg_tps = round(sum(pos_avgs) / len(pos_avgs), 2) if pos_avgs else 0.0
        if avg_tps > max_tps:
            max_tps = avg_tps
        latest = timed[0]
        return {
            "avg_tokens_per_second": avg_tps,
            "max_tokens_per_second": round(max_tps, 2),
            "latest_avg_tokens_per_second": round(latest.throughput.avg_tokens_per_second, 2),
            "latest_max_tokens_per_second": round(latest.throughput.max_tokens_per_second, 2),
            "generation_seconds": round(total_gen, 2),
            "timed_completion_tokens": total_comp,
            "samples": sum(max(0, r.throughput.samples) for r in timed),
            "run_count": len(timed),
        }

    def get_issue_throughput(
        self,
        issue_number: int,
        target_repo: str | None = None,
    ) -> dict[str, Any] | None:
        """Aggregate max & average tokens/sec across all runs recorded for a single issue."""
        runs = self.list_runs_for_issue(issue_number, limit=100, target_repo=target_repo)
        agg = self.aggregate_throughput(runs)
        if agg is None:
            return None
        return {"issue_number": issue_number, **agg}

    def get_issues_throughput_map(
        self,
        target_repo: str | None = None,
    ) -> dict[int, dict[str, Any]]:
        """Batch-aggregate max & average tokens/sec per issue in a single query."""
        with self._connect() as conn:
            if target_repo:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE lower(target_repo) = lower(?) "
                    "ORDER BY started_at DESC",
                    (target_repo,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs ORDER BY started_at DESC",
                ).fetchall()
        grouped: dict[int, list[RunSummary]] = {}
        for row in rows:
            summary = self._row_to_run_summary(row)
            grouped.setdefault(summary.issue_number, []).append(summary)
        result: dict[int, dict[str, Any]] = {}
        for issue_num, issue_runs in grouped.items():
            agg = self.aggregate_throughput(issue_runs)
            if agg is not None:
                result[issue_num] = {"issue_number": issue_num, **agg}
        return result

    def list_runs(
        self,
        limit: int = 20,
        target_repo: str | None = None,
    ) -> list[RunSummary]:
        with self._connect() as conn:
            if target_repo:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE lower(target_repo) = lower(?) "
                    "ORDER BY started_at DESC LIMIT ?",
                    (target_repo, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_run_summary(row) for row in rows]

    def list_runs_since(
        self,
        *,
        since_iso: str | None = None,
        limit: int = 2000,
        target_repo: str | None = None,
    ) -> list[RunSummary]:
        """List runs ordered newest-first with optional target_repo and started_at lower bound."""
        clauses: list[str] = []
        params: list[Any] = []
        if target_repo:
            clauses.append("lower(target_repo) = lower(?)")
            params.append(target_repo)
        if since_iso:
            clauses.append("started_at >= ?")
            params.append(since_iso)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 5000)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM runs {where_sql} ORDER BY started_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_run_summary(row) for row in rows]

    def get_run(self, run_id: str) -> RunSummary | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return self._row_to_run_summary(row) if row is not None else None

    def list_runs_for_issue(
        self,
        issue_number: int,
        limit: int = 20,
        target_repo: str | None = None,
    ) -> list[RunSummary]:
        with self._connect() as conn:
            if target_repo:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE issue_number = ? AND lower(target_repo) = lower(?) "
                    "ORDER BY started_at DESC LIMIT ?",
                    (issue_number, target_repo, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE issue_number = ? ORDER BY started_at DESC LIMIT ?",
                    (issue_number, limit),
                ).fetchall()
        return [self._row_to_run_summary(row) for row in rows]

    def list_runs_for_issue_chronological(
        self,
        issue_number: int,
        *,
        limit: int = 100,
        target_repo: str | None = None,
    ) -> list[RunSummary]:
        """List runs for an issue ordered oldest -> newest for lifecycle reconstruction."""
        with self._connect() as conn:
            if target_repo:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE issue_number = ? AND lower(target_repo) = lower(?) "
                    "ORDER BY started_at ASC, rowid ASC LIMIT ?",
                    (issue_number, target_repo, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE issue_number = ? "
                    "ORDER BY started_at ASC, rowid ASC LIMIT ?",
                    (issue_number, limit),
                ).fetchall()
        return [self._row_to_run_summary(row) for row in rows]

    @staticmethod
    def _enrich_role_event(record: dict[str, Any], summary: str = "") -> dict[str, Any]:
        tier, effective_role = classify_role_event(
            str(record.get("role") or ""),
            str(record.get("model") or ""),
            summary=summary,
            transcript_path=str(record.get("transcript_path") or ""),
        )
        return {
            **record,
            "tier": tier,
            "effective_role": effective_role,
            "uncached_tokens": event_uncached_tokens(record),
        }

    def get_role_events(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM role_events WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        return [self._enrich_role_event(dict(row)) for row in rows]

    def get_role_events_for_runs(self, run_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Batch-load raw role_events rows grouped by run_id in chronological id order."""
        unique_ids = list(dict.fromkeys(r for r in run_ids if r))
        if not unique_ids:
            return {}
        grouped: dict[str, list[dict[str, Any]]] = {rid: [] for rid in unique_ids}
        chunk_size = 400
        with self._connect() as conn:
            for idx in range(0, len(unique_ids), chunk_size):
                chunk = unique_ids[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM role_events WHERE run_id IN ({placeholders}) ORDER BY id ASC",
                    chunk,
                ).fetchall()
                for row in rows:
                    rec = dict(row)
                    rid = str(rec.get("run_id") or "")
                    if rid in grouped:
                        grouped[rid].append(rec)
        return grouped

    def get_run_provenance(self, run_id: str) -> dict[str, Any]:
        """Compute Local vs. Frontier provenance metrics for a single run."""
        return compute_run_provenance(self.get_role_events(run_id))

    def get_runs_provenance_map(self, run_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Batch-compute Local vs. Frontier provenance for a list of run IDs in one query."""
        unique_ids = list(dict.fromkeys(r for r in run_ids if r))
        if not unique_ids:
            return {}
        grouped: dict[str, list[dict[str, Any]]] = {rid: [] for rid in unique_ids}
        placeholders = ",".join("?" for _ in unique_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM role_events WHERE run_id IN ({placeholders}) ORDER BY id ASC",
                unique_ids,
            ).fetchall()
        for row in rows:
            rec = dict(row)
            rid = str(rec.get("run_id") or "")
            if rid in grouped:
                grouped[rid].append(rec)
        return {rid: compute_run_provenance(evs) for rid, evs in grouped.items()}

    def get_aggregate_provenance(
        self,
        *,
        limit: int = 100,
        target_repo: str | None = None,
    ) -> dict[str, Any]:
        """Compute aggregate Local vs. Frontier provenance across recent runs."""
        runs = self.list_runs(limit=limit, target_repo=target_repo)
        prov_map = self.get_runs_provenance_map([r.run_id for r in runs])
        return aggregate_provenance_summaries([prov_map[r.run_id] for r in runs])

    def get_role_event_artifact(self, run_id: str, event_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM role_events WHERE run_id = ? AND id = ?",
                (run_id, event_id),
            ).fetchone()
        if row is None:
            return None
        record = dict(row)
        transcript_path = Path(record.get("transcript_path") or "")
        artifact: dict[str, Any] = {}
        if transcript_path.is_file():
            try:
                loaded = json.loads(transcript_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    artifact = loaded
            except (OSError, json.JSONDecodeError):
                artifact = {}
        structured_output = artifact.get("structured_output", {})
        summary = (
            str(structured_output.get("summary") or "")
            if isinstance(structured_output, dict)
            else ""
        )
        enriched = self._enrich_role_event(record, summary=summary)
        return {
            **enriched,
            "structured_output": structured_output,
            "transcript": artifact.get("transcript", []),
        }

    def has_diff_artifact(self, run_id: str) -> bool:
        return (self.artifacts_dir / run_id / "final.diff").is_file()

    def get_diff_artifact(self, run_id: str) -> str | None:
        diff_path = self.artifacts_dir / run_id / "final.diff"
        if not diff_path.is_file():
            return None
        return diff_path.read_text(encoding="utf-8", errors="replace")

    def _safe_run_artifact_dir(self, run_id: str) -> Path | None:
        cleaned = (run_id or "").strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned or "\x00" in cleaned:
            return None
        root = self.artifacts_dir.resolve()
        candidate = (root / cleaned).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        return candidate

    def save_ui_verification_artifact(
        self,
        run_id: str,
        report: dict[str, Any],
        screenshots: list[tuple[Path, str]] | None = None,
    ) -> Path:
        run_dir = self._safe_run_artifact_dir(run_id)
        if run_dir is None:
            raise ValueError(f"Invalid run_id for UI verification artifact: '{run_id}'")
        run_dir.mkdir(parents=True, exist_ok=True)
        if screenshots:
            shots_dir = run_dir / "ui_verification"
            shots_dir.mkdir(parents=True, exist_ok=True)
            for src_path, filename in screenshots:
                safe_name = Path(filename).name
                if (
                    not safe_name
                    or "/" in safe_name
                    or "\\" in safe_name
                    or ".." in safe_name
                    or not safe_name.lower().endswith(".png")
                ):
                    continue
                if src_path.is_file():
                    shutil.copy2(src_path, shots_dir / safe_name)
        report_path = run_dir / "ui_verification.json"
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report_path

    def has_ui_verification_artifact(self, run_id: str) -> bool:
        run_dir = self._safe_run_artifact_dir(run_id)
        if run_dir is None:
            return False
        return (run_dir / "ui_verification.json").is_file()

    def get_ui_verification_artifact(self, run_id: str) -> dict[str, Any] | None:
        run_dir = self._safe_run_artifact_dir(run_id)
        if run_dir is None:
            return None
        report_path = run_dir / "ui_verification.json"
        if not report_path.is_file():
            return None
        try:
            loaded = json.loads(report_path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    def get_ui_screenshot_path(self, run_id: str, filename: str) -> Path | None:
        """Resolve a UI verification PNG screenshot strictly inside the run's ui_verification dir."""
        run_dir = self._safe_run_artifact_dir(run_id)
        if run_dir is None:
            return None
        cleaned = (filename or "").strip()
        if (
            not cleaned
            or "/" in cleaned
            or "\\" in cleaned
            or ".." in cleaned
            or "\x00" in cleaned
            or not cleaned.lower().endswith(".png")
        ):
            return None
        shots_root = (run_dir / "ui_verification").resolve()
        candidate = (shots_root / cleaned).resolve()
        try:
            candidate.relative_to(shots_root)
        except ValueError:
            return None
        if not candidate.is_file():
            return None
        return candidate

    # ------------------------------------------------------------------
    # Human-Needed Notifications
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_notification(row: sqlite3.Row) -> dict[str, Any]:
        raw_delivery = row["delivery_results_json"] or "[]"
        try:
            delivery = json.loads(raw_delivery)
            if not isinstance(delivery, list):
                delivery = []
        except json.JSONDecodeError:
            delivery = []
        return {
            "id": int(row["id"]),
            "kind": str(row["kind"]),
            "severity": str(row["severity"]),
            "target_repo": str(row["target_repo"]),
            "issue_number": int(row["issue_number"]) if row["issue_number"] is not None else None,
            "issue_title": str(row["issue_title"]),
            "run_id": str(row["run_id"]),
            "title": str(row["title"]),
            "message": str(row["message"]),
            "issue_url": str(row["issue_url"]),
            "pr_url": str(row["pr_url"]),
            "acknowledged": bool(row["acknowledged"]),
            "acknowledged_at": str(row["acknowledged_at"]) or None,
            "delivery_results": delivery,
            "created_at": str(row["created_at"]),
        }

    def record_notification(
        self,
        *,
        kind: str,
        title: str,
        message: str,
        severity: str = "urgent",
        target_repo: str = "",
        issue_number: int | None = None,
        issue_title: str = "",
        run_id: str = "",
        issue_url: str = "",
        pr_url: str = "",
        created_at: str | None = None,
        acknowledged: bool = False,
    ) -> dict[str, Any]:
        ts = created_at or datetime.now(UTC).isoformat()
        ack_at = ts if acknowledged else ""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO notifications (
                    kind, severity, target_repo, issue_number, issue_title, run_id,
                    title, message, issue_url, pr_url, acknowledged, acknowledged_at,
                    delivery_results_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?)
                """,
                (
                    kind,
                    severity,
                    target_repo,
                    issue_number,
                    issue_title,
                    run_id,
                    title,
                    message,
                    issue_url,
                    pr_url,
                    1 if acknowledged else 0,
                    ack_at,
                    ts,
                ),
            )
            notif_id = int(cur.lastrowid or 0)
            row = conn.execute(
                "SELECT * FROM notifications WHERE id = ?",
                (notif_id,),
            ).fetchone()
        assert row is not None
        return self._row_to_notification(row)

    def get_notification(self, notification_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM notifications WHERE id = ?",
                (notification_id,),
            ).fetchone()
        return self._row_to_notification(row) if row is not None else None

    def has_notification_for_run(self, run_id: str, kind: str | None = None) -> bool:
        if not run_id:
            return False
        with self._connect() as conn:
            if kind:
                row = conn.execute(
                    "SELECT 1 FROM notifications WHERE run_id = ? AND kind = ? LIMIT 1",
                    (run_id, kind),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM notifications WHERE run_id = ? LIMIT 1",
                    (run_id,),
                ).fetchone()
        return row is not None

    def list_notifications(
        self,
        *,
        limit: int = 50,
        unread_only: bool = False,
        since_id: int | None = None,
        target_repo: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if unread_only:
            clauses.append("acknowledged = 0")
        if since_id is not None and since_id > 0:
            clauses.append("id > ?")
            params.append(since_id)
        if target_repo:
            clauses.append("lower(target_repo) = lower(?)")
            params.append(target_repo)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 200)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM notifications {where_sql} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_notification(row) for row in rows]

    def count_unread_notifications(self, target_repo: str | None = None) -> int:
        with self._connect() as conn:
            if target_repo:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM notifications "
                    "WHERE acknowledged = 0 AND lower(target_repo) = lower(?)",
                    (target_repo,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM notifications WHERE acknowledged = 0"
                ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def latest_notification_id(self, target_repo: str | None = None) -> int:
        with self._connect() as conn:
            if target_repo:
                row = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) AS max_id FROM notifications "
                    "WHERE lower(target_repo) = lower(?)",
                    (target_repo,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) AS max_id FROM notifications"
                ).fetchone()
        return int(row["max_id"]) if row is not None else 0

    def acknowledge_notification(self, notification_id: int) -> dict[str, Any] | None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE notifications SET acknowledged = 1, acknowledged_at = ? "
                "WHERE id = ? AND acknowledged = 0",
                (now, notification_id),
            )
            row = conn.execute(
                "SELECT * FROM notifications WHERE id = ?",
                (notification_id,),
            ).fetchone()
        return self._row_to_notification(row) if row is not None else None

    def acknowledge_all_notifications(self, target_repo: str | None = None) -> int:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            if target_repo:
                cur = conn.execute(
                    "UPDATE notifications SET acknowledged = 1, acknowledged_at = ? "
                    "WHERE acknowledged = 0 AND lower(target_repo) = lower(?)",
                    (now, target_repo),
                )
            else:
                cur = conn.execute(
                    "UPDATE notifications SET acknowledged = 1, acknowledged_at = ? "
                    "WHERE acknowledged = 0",
                    (now,),
                )
        return int(cur.rowcount or 0)

    def update_notification_delivery(
        self,
        notification_id: int,
        delivery_results: list[dict[str, Any]],
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE notifications SET delivery_results_json = ? WHERE id = ?",
                (json.dumps(delivery_results), notification_id),
            )

    # ------------------------------------------------------------------
    # Holistic System Audits
    # ------------------------------------------------------------------

    def _safe_system_audit_path(self, audit_id: str) -> Path:
        cleaned = (audit_id or "").strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned or "\x00" in cleaned:
            raise ValueError(f"Invalid audit_id: '{audit_id}'")
        root = self.system_audits_dir.resolve()
        candidate = (root / f"{cleaned}.json").resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Invalid audit_id path traversal: '{audit_id}'") from exc
        return candidate

    @staticmethod
    def _row_to_system_audit(row: sqlite3.Row) -> SystemAuditReport:
        from vibefab.system_audit import (
            AutoRemediationSummary,
            ComponentScorecard,
            SystemAuditFinding,
            SystemAuditReport,
        )

        keys = row.keys()
        try:
            raw_scorecards = json.loads(row["scorecards_json"] or "[]")
        except json.JSONDecodeError:
            raw_scorecards = []
        try:
            raw_findings = json.loads(row["findings_json"] or "[]")
        except json.JSONDecodeError:
            raw_findings = []
        try:
            raw_focus = (
                json.loads(row["focus_components_json"] or "[]")
                if "focus_components_json" in keys
                else []
            )
        except json.JSONDecodeError:
            raw_focus = []

        auto_remediation: AutoRemediationSummary | None = None
        if "auto_remediation_json" in keys and row["auto_remediation_json"]:
            try:
                raw_ar = json.loads(row["auto_remediation_json"])
                if isinstance(raw_ar, dict):
                    auto_remediation = AutoRemediationSummary.model_validate(raw_ar)
            except (json.JSONDecodeError, ValueError):
                auto_remediation = None

        scorecards = [
            ComponentScorecard.model_validate(item)
            for item in (raw_scorecards if isinstance(raw_scorecards, list) else [])
            if isinstance(item, dict)
        ]
        findings = [
            SystemAuditFinding.model_validate(item)
            for item in (raw_findings if isinstance(raw_findings, list) else [])
            if isinstance(item, dict)
        ]
        focus_components = (
            [str(c) for c in raw_focus if str(c).strip()] if isinstance(raw_focus, list) else []
        )

        return SystemAuditReport(
            audit_id=str(row["audit_id"]),
            target_repo=str(row["target_repo"] or ""),
            commit_sha=str(row["commit_sha"] or ""),
            merged_prs_since_last_audit=int(row["merged_prs_since_last_audit"] or 0),
            trigger=row["trigger"] if row["trigger"] in {"manual", "periodic", "epic_complete"} else "manual",
            overall_grade=str(row["overall_grade"] or "N/A"),
            executive_summary=str(row["executive_summary"] or ""),
            scorecards=scorecards,
            findings=findings,
            model=str(row["model"] or ""),
            provider=str(row["provider"] or ""),
            effort=str(row["effort"] or "") if "effort" in keys else "",
            focus_components=focus_components,
            skill_used=str(row["skill_used"] or "") if "skill_used" in keys else "",
            usage=TokenUsage(
                prompt_tokens=int(row["prompt_tokens"] or 0),
                cached_tokens=int(row["cached_tokens"] or 0),
                completion_tokens=int(row["completion_tokens"] or 0),
                estimated_cost_usd=float(row["estimated_cost_usd"] or 0.0),
            ),
            created_at=str(row["created_at"] or ""),
            duration_seconds=float(row["duration_seconds"] or 0.0),
            status=row["status"] if row["status"] in {"running", "completed", "failed"} else "completed",
            error=str(row["error"] or ""),
            auto_remediation=auto_remediation,
        )

    def save_system_audit(self, report: SystemAuditReport) -> Path:
        """Persist a `SystemAuditReport` into SQLite (`system_audits`) and JSON artifact on disk."""
        self.system_audits_dir.mkdir(parents=True, exist_ok=True)
        artifact_path = self._safe_system_audit_path(report.audit_id)
        artifact_path.write_text(
            json.dumps(report.model_dump(), indent=2),
            encoding="utf-8",
        )
        auto_rem_json = (
            json.dumps(report.auto_remediation.model_dump())
            if report.auto_remediation is not None
            else ""
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO system_audits (
                    audit_id, target_repo, commit_sha, merged_prs_since_last_audit, trigger,
                    overall_grade, executive_summary, scorecards_json, findings_json,
                    model, provider, effort, focus_components_json, skill_used,
                    prompt_tokens, cached_tokens, completion_tokens, estimated_cost_usd,
                    created_at, duration_seconds, status, error, artifact_path,
                    auto_remediation_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report.audit_id,
                    report.target_repo,
                    report.commit_sha,
                    report.merged_prs_since_last_audit,
                    report.trigger,
                    report.overall_grade,
                    report.executive_summary,
                    json.dumps([s.model_dump() for s in report.scorecards]),
                    json.dumps([f.model_dump() for f in report.findings]),
                    report.model,
                    report.provider,
                    report.effort,
                    json.dumps(list(report.focus_components)),
                    report.skill_used,
                    report.usage.prompt_tokens,
                    report.usage.cached_tokens,
                    report.usage.completion_tokens,
                    report.usage.estimated_cost_usd,
                    report.created_at,
                    report.duration_seconds,
                    report.status,
                    report.error,
                    str(artifact_path),
                    auto_rem_json,
                ),
            )
        return artifact_path

    def get_system_audit(self, audit_id: str) -> SystemAuditReport | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM system_audits WHERE audit_id = ?",
                (audit_id,),
            ).fetchone()
        return self._row_to_system_audit(row) if row is not None else None

    def list_system_audits(
        self,
        *,
        target_repo: str | None = None,
        limit: int = 50,
    ) -> list[SystemAuditReport]:
        clamped = max(1, min(limit, 200))
        with self._connect() as conn:
            if target_repo:
                rows = conn.execute(
                    "SELECT * FROM system_audits WHERE lower(target_repo) = lower(?) "
                    "ORDER BY created_at DESC LIMIT ?",
                    (target_repo, clamped),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM system_audits ORDER BY created_at DESC LIMIT ?",
                    (clamped,),
                ).fetchall()
        return [self._row_to_system_audit(row) for row in rows]

    def link_system_audit_findings_to_refinement(
        self,
        audit_id: str,
        finding_ids: list[str],
        refinement_session_id: str,
    ) -> SystemAuditReport | None:
        """Persist `refinement_session_id` onto selected findings and move open findings to `in_refinement`."""
        report = self.get_system_audit(audit_id)
        if report is None:
            return None
        wanted = {fid.strip() for fid in finding_ids if fid and fid.strip()}
        changed = False
        for finding in report.findings:
            if finding.id in wanted:
                finding.refinement_session_id = refinement_session_id
                if finding.published_issue_numbers and finding.status != "resolved":
                    finding.status = "pending_fix"
                elif finding.status == "open":
                    finding.status = "in_refinement"
                changed = True
        if changed:
            self.save_system_audit(report)
        return report

    def link_system_audit_findings_to_issues(
        self,
        *,
        refinement_session_id: str,
        issue_numbers: list[int],
        audit_id: str | None = None,
        finding_ids: list[str] | None = None,
        finding_issue_map: dict[str, list[int]] | None = None,
    ) -> list[SystemAuditReport]:
        """Link published GitHub issue numbers onto audit findings and move them to `pending_fix`."""
        all_nums = list(dict.fromkeys(int(n) for n in issue_numbers if int(n) > 0))
        if not all_nums:
            return []

        reports: list[SystemAuditReport] = []
        if audit_id and audit_id.strip():
            direct = self.get_system_audit(audit_id.strip())
            if direct is not None:
                reports.append(direct)

        # Fallback for sessions created prior to `source_audit_id` tracking
        if not reports and refinement_session_id.strip():
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM system_audits WHERE findings_json LIKE ? ORDER BY created_at DESC",
                    (f'%"{refinement_session_id.strip()}"%',),
                ).fetchall()
            reports.extend(self._row_to_system_audit(r) for r in rows)

        wanted_fids = {fid.strip() for fid in (finding_ids or []) if fid and fid.strip()}
        updated_reports: list[SystemAuditReport] = []
        for report in reports:
            changed = False
            for finding in report.findings:
                matched = (
                    (finding.id in wanted_fids)
                    if wanted_fids
                    else (finding.refinement_session_id == refinement_session_id)
                )
                if not matched and finding.refinement_session_id == refinement_session_id:
                    matched = True
                if not matched:
                    continue
                mapped = (
                    [int(n) for n in finding_issue_map.get(finding.id, []) if int(n) > 0]
                    if finding_issue_map
                    else []
                )
                nums_for_finding = list(dict.fromkeys(mapped)) if mapped else all_nums
                merged_nums = list(dict.fromkeys([*finding.published_issue_numbers, *nums_for_finding]))
                if merged_nums != finding.published_issue_numbers:
                    finding.published_issue_numbers = merged_nums
                    changed = True
                if refinement_session_id and not finding.refinement_session_id:
                    finding.refinement_session_id = refinement_session_id
                    changed = True
                if finding.status != "pending_fix":
                    finding.status = "pending_fix"
                    changed = True
            if changed:
                self.save_system_audit(report)
                updated_reports.append(report)
        return updated_reports

    def unlink_refinement_session_from_system_audits(
        self,
        refinement_session_id: str,
    ) -> list[SystemAuditReport]:
        """Clear deleted refinement session links; restore unpublished findings back to `open`."""
        sid = refinement_session_id.strip()
        if not sid:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM system_audits WHERE findings_json LIKE ? ORDER BY created_at DESC",
                (f'%"{sid}"%',),
            ).fetchall()
        updated_reports: list[SystemAuditReport] = []
        for row in rows:
            report = self._row_to_system_audit(row)
            changed = False
            for finding in report.findings:
                if finding.refinement_session_id != sid:
                    continue
                finding.refinement_session_id = None
                if not finding.published_issue_numbers and finding.status == "in_refinement":
                    finding.status = "open"
                changed = True
            if changed:
                self.save_system_audit(report)
                updated_reports.append(report)
        return updated_reports

    def resolve_system_audit_findings_for_issue(
        self,
        target_repo: str,
        issue_number: int,
    ) -> list[SystemAuditReport]:
        """Move `pending_fix` audit findings to `resolved` once all linked issues have completed (`status:done`)."""
        if issue_number <= 0:
            return []
        with self._connect() as conn:
            audit_rows = conn.execute(
                "SELECT * FROM system_audits WHERE lower(target_repo) = lower(?) ORDER BY created_at DESC LIMIT 50",
                (target_repo,),
            ).fetchall()
            done_rows = conn.execute(
                "SELECT DISTINCT issue_number FROM runs WHERE lower(target_repo) = lower(?) AND final_status = ?",
                (target_repo, StatusLabel.DONE.value),
            ).fetchall()
        done_issues = {int(r["issue_number"]) for r in done_rows if r["issue_number"] is not None}
        done_issues.add(int(issue_number))

        updated_reports: list[SystemAuditReport] = []
        for row in audit_rows:
            report = self._row_to_system_audit(row)
            changed = False
            for finding in report.findings:
                if finding.status != "pending_fix" or not finding.published_issue_numbers:
                    continue
                if issue_number not in finding.published_issue_numbers:
                    continue
                if all(n in done_issues for n in finding.published_issue_numbers):
                    finding.status = "resolved"
                    changed = True
            if changed:
                self.save_system_audit(report)
                updated_reports.append(report)
        return updated_reports

    def count_merged_runs_since(
        self,
        target_repo: str,
        *,
        since_iso: str | None = None,
    ) -> int:
        """Count distinct completed `status:done` runs for `target_repo` since `since_iso`."""
        with self._connect() as conn:
            if since_iso:
                row = conn.execute(
                    """
                    SELECT COUNT(DISTINCT issue_number) AS cnt
                    FROM runs
                    WHERE lower(target_repo) = lower(?)
                      AND final_status = ?
                      AND COALESCE(NULLIF(finished_at, ''), started_at) > ?
                    """,
                    (target_repo, StatusLabel.DONE.value, since_iso),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(DISTINCT issue_number) AS cnt
                    FROM runs
                    WHERE lower(target_repo) = lower(?)
                      AND final_status = ?
                    """,
                    (target_repo, StatusLabel.DONE.value),
                ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    # ------------------------------------------------------------------
    # Complexity & Risk Router Decisions + History Queries
    # ------------------------------------------------------------------

    def save_router_decisions(
        self,
        run_id: str,
        decisions: RunRouterDecisions | dict[str, Any],
    ) -> Path:
        """Persist `router_decisions` (plan + pre_build + pre_merge) in run artifacts and SQLite."""
        run_dir = self._safe_run_artifact_dir(run_id)
        if run_dir is None:
            raise ValueError(f"Invalid run_id for router decisions artifact: '{run_id}'")
        run_dir.mkdir(parents=True, exist_ok=True)
        payload = (
            decisions.model_dump()
            if isinstance(decisions, RunRouterDecisions)
            else RunRouterDecisions.model_validate(decisions).model_dump()
        )
        existing = self.get_router_decisions(run_id) or {}
        merged: dict[str, Any] = {
            "plan": payload.get("plan") or existing.get("plan"),
            "pre_build": payload.get("pre_build") or existing.get("pre_build"),
            "pre_merge": payload.get("pre_merge") or existing.get("pre_merge"),
        }
        artifact_path = run_dir / "router_decisions.json"
        artifact_path.write_text(json.dumps(merged, indent=2), encoding="utf-8")
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET router_decisions_json = ? WHERE run_id = ?",
                (json.dumps(merged), run_id),
            )
        return artifact_path

    def get_router_decisions(self, run_id: str) -> dict[str, Any] | None:
        """Return persisted `router_decisions` dict for `run_id`, or None if unavailable."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT router_decisions_json FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is not None and row["router_decisions_json"]:
            try:
                loaded = json.loads(row["router_decisions_json"])
                if isinstance(loaded, dict) and (
                    loaded.get("plan") or loaded.get("pre_build") or loaded.get("pre_merge")
                ):
                    return loaded
            except (TypeError, ValueError):
                pass
        run_dir = self._safe_run_artifact_dir(run_id)
        if run_dir is None:
            return None
        artifact_path = run_dir / "router_decisions.json"
        if not artifact_path.is_file():
            return None
        try:
            loaded = json.loads(artifact_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and (
                loaded.get("plan") or loaded.get("pre_build") or loaded.get("pre_merge")
            ):
                return loaded
        except (OSError, json.JSONDecodeError):
            return None
        return None

    def get_runs_router_decisions_map(
        self,
        run_ids: list[str],
    ) -> dict[str, dict[str, Any] | None]:
        """Batch-load persisted `router_decisions` for a list of run IDs."""
        unique_ids = list(dict.fromkeys(r for r in run_ids if r))
        if not unique_ids:
            return {}
        result: dict[str, dict[str, Any] | None] = {rid: None for rid in unique_ids}
        placeholders = ",".join("?" for _ in unique_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT run_id, router_decisions_json FROM runs WHERE run_id IN ({placeholders})",
                unique_ids,
            ).fetchall()
        for row in rows:
            rid = str(row["run_id"] or "")
            raw = row["router_decisions_json"]
            if rid in result and raw:
                try:
                    loaded = json.loads(raw)
                    if isinstance(loaded, dict) and (
                        loaded.get("plan") or loaded.get("pre_build") or loaded.get("pre_merge")
                    ):
                        result[rid] = loaded
                except (TypeError, ValueError):
                    pass
        return result

    def get_issue_local_failure_stats(
        self,
        issue_number: int,
        *,
        target_repo: str | None = None,
    ) -> tuple[int, bool]:
        """Return `(prior_failed_local_runs, prior_local_cap_exhausted)` for an issue."""
        runs = self.list_runs_for_issue(issue_number, limit=50, target_repo=target_repo)
        failed_local = 0
        cap_exhausted = False
        cap_markers = (
            "token",
            "budget",
            "cost",
            "rework",
            "stagnant",
            "stalled",
            "wall-clock",
            "wall time",
            "exceeded maximum",
        )
        for run in runs:
            if run.final_status != StatusLabel.NEEDS_HUMAN:
                continue
            events = self.get_role_events(run.run_id)
            prov = compute_run_provenance(events)
            if prov["local_calls"] > 0 or not events:
                failed_local += 1
                reason_low = (run.reason or "").lower()
                if any(marker in reason_low for marker in cap_markers):
                    cap_exhausted = True
        return failed_local, cap_exhausted

    def count_frontier_build_escapes_since(
        self,
        *,
        hours: int = 24,
        target_repo: str | None = None,
    ) -> int:
        """Count Frontier build escape (`fallback_unblock`) events in the trailing `hours` window."""
        cutoff = (datetime.now(UTC) - timedelta(hours=max(1, hours))).isoformat()
        with self._connect() as conn:
            if target_repo:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM role_events re
                    JOIN runs r ON r.run_id = re.run_id
                    WHERE lower(r.target_repo) = lower(?)
                      AND lower(re.role) = ?
                      AND re.created_at >= ?
                    """,
                    (target_repo, RoleName.FALLBACK_UNBLOCK.value, cutoff),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM role_events
                    WHERE lower(role) = ?
                      AND created_at >= ?
                    """,
                    (RoleName.FALLBACK_UNBLOCK.value, cutoff),
                ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def count_block_resolutions_since(
        self,
        *,
        hours: int = 24,
        target_repo: str | None = None,
    ) -> int:
        """Count non-error Frontier block-resolver (`block_resolver`) events in the trailing `hours` window."""
        cutoff = (datetime.now(UTC) - timedelta(hours=max(1, hours))).isoformat()
        with self._connect() as conn:
            if target_repo:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM role_events re
                    JOIN runs r ON r.run_id = re.run_id
                    WHERE lower(r.target_repo) = lower(?)
                      AND lower(re.role) = ?
                      AND lower(COALESCE(re.decision, '')) != 'error'
                      AND re.created_at >= ?
                    """,
                    (target_repo, RoleName.BLOCK_RESOLVER.value, cutoff),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM role_events
                    WHERE lower(role) = ?
                      AND lower(COALESCE(decision, '')) != 'error'
                      AND created_at >= ?
                    """,
                    (RoleName.BLOCK_RESOLVER.value, cutoff),
                ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def count_issue_block_resolutions(
        self,
        issue_number: int,
        *,
        target_repo: str | None = None,
    ) -> int:
        """Count completed non-error block-resolver attempts for a specific issue in SQLite."""
        with self._connect() as conn:
            if target_repo:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM role_events re
                    JOIN runs r ON r.run_id = re.run_id
                    WHERE lower(r.target_repo) = lower(?)
                      AND r.issue_number = ?
                      AND lower(re.role) = ?
                      AND lower(COALESCE(re.decision, '')) != 'error'
                    """,
                    (target_repo, issue_number, RoleName.BLOCK_RESOLVER.value),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM role_events re
                    JOIN runs r ON r.run_id = re.run_id
                    WHERE r.issue_number = ?
                      AND lower(re.role) = ?
                      AND lower(COALESCE(re.decision, '')) != 'error'
                    """,
                    (issue_number, RoleName.BLOCK_RESOLVER.value),
                ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def count_issue_block_resolver_errors_since(
        self,
        issue_number: int,
        *,
        hours: int = 24,
        target_repo: str | None = None,
    ) -> int:
        """Count provider/timeout error block-resolver events for an issue in the trailing window."""
        cutoff = (datetime.now(UTC) - timedelta(hours=max(1, hours))).isoformat()
        with self._connect() as conn:
            if target_repo:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM role_events re
                    JOIN runs r ON r.run_id = re.run_id
                    WHERE lower(r.target_repo) = lower(?)
                      AND r.issue_number = ?
                      AND lower(re.role) = ?
                      AND lower(COALESCE(re.decision, '')) = 'error'
                      AND re.created_at >= ?
                    """,
                    (target_repo, issue_number, RoleName.BLOCK_RESOLVER.value, cutoff),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM role_events re
                    JOIN runs r ON r.run_id = re.run_id
                    WHERE r.issue_number = ?
                      AND lower(re.role) = ?
                      AND lower(COALESCE(re.decision, '')) = 'error'
                      AND re.created_at >= ?
                    """,
                    (issue_number, RoleName.BLOCK_RESOLVER.value, cutoff),
                ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    # ------------------------------------------------------------------
    # Human-readable UI summary cache (content-hashed, persistent)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_human_summary(row: sqlite3.Row) -> dict[str, Any]:
        bullets_raw = row["bullets_json"] or "[]"
        try:
            parsed = json.loads(bullets_raw)
            bullets = [str(item).strip() for item in parsed if str(item).strip()] if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            bullets = []
        return {
            "cache_key": str(row["cache_key"]),
            "kind": str(row["kind"]),
            "prompt_version": str(row["prompt_version"]),
            "model": str(row["model"] or ""),
            "summary": str(row["summary"] or ""),
            "bullets": bullets,
            "source_chars": int(row["source_chars"] or 0),
            "created_at": str(row["created_at"] or ""),
        }

    def get_human_summary(self, cache_key: str) -> dict[str, Any] | None:
        """Fetch a single cached plain-English summary by content hash key."""
        if not cache_key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT cache_key, kind, prompt_version, model, summary,
                       bullets_json, source_chars, created_at
                FROM human_summaries
                WHERE cache_key = ?
                """,
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_human_summary(row)

    def get_human_summaries_batch(self, cache_keys: list[str]) -> dict[str, dict[str, Any]]:
        """Fetch multiple cached plain-English summaries in one query."""
        unique_keys = list(dict.fromkeys(k for k in cache_keys if k))
        if not unique_keys:
            return {}
        results: dict[str, dict[str, Any]] = {}
        # Chunk to stay well within SQLite parameter limits.
        chunk_size = 200
        with self._connect() as conn:
            for start in range(0, len(unique_keys), chunk_size):
                chunk = unique_keys[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT cache_key, kind, prompt_version, model, summary,
                           bullets_json, source_chars, created_at
                    FROM human_summaries
                    WHERE cache_key IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()
                for row in rows:
                    item = self._row_to_human_summary(row)
                    results[item["cache_key"]] = item
        return results

    def save_human_summary(
        self,
        cache_key: str,
        *,
        kind: str,
        prompt_version: str,
        model: str,
        summary: str,
        bullets: list[str],
        source_chars: int,
    ) -> dict[str, Any]:
        """Insert or replace a cached plain-English summary."""
        created_at = datetime.now(UTC).isoformat()
        clean_bullets = [str(b).strip() for b in bullets if str(b).strip()][:5]
        bullets_json = json.dumps(clean_bullets, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO human_summaries (
                    cache_key, kind, prompt_version, model, summary,
                    bullets_json, source_chars, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cache_key,
                    kind,
                    prompt_version,
                    model,
                    summary,
                    bullets_json,
                    int(source_chars),
                    created_at,
                ),
            )
            conn.commit()
        return {
            "cache_key": cache_key,
            "kind": kind,
            "prompt_version": prompt_version,
            "model": model,
            "summary": summary,
            "bullets": clean_bullets,
            "source_chars": int(source_chars),
            "created_at": created_at,
        }

    def delete_human_summary(self, cache_key: str) -> None:
        """Delete a cached summary so the next request regenerates it."""
        if not cache_key:
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM human_summaries WHERE cache_key = ?", (cache_key,))
            conn.commit()



