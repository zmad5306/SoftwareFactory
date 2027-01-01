"""Local-model plain-English summarizer for verbose AI-generated UI text.

Turns raw GitHub markdown, JSON stage outputs, LLM transcripts, QA failure logs,
UAT review comments, and system audit findings into concise, plain-spoken English
without AI buzzwords, backed by a persistent content-hashed SQLite cache.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections.abc import Callable
from typing import Any, Literal

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig
from vibefab.llm import LiteLLMGateway, LLMGateway
from vibefab.models import RoleName

logger = logging.getLogger(__name__)

SUMMARY_PROMPT_VERSION = "v1"

SummaryKind = Literal[
    "issue_description",
    "issue_comment",
    "pr_comment",
    "run_reason",
    "stage_output",
    "transcript",
    "rework_feedback",
    "review_findings",
    "qa_output",
    "audit_summary",
    "audit_finding",
    "refinement_story",
    "refinement_prose",
    "notification",
    "generic",
]

VALID_SUMMARY_KINDS: frozenset[str] = frozenset(
    {
        "issue_description",
        "issue_comment",
        "pr_comment",
        "run_reason",
        "stage_output",
        "transcript",
        "rework_feedback",
        "review_findings",
        "qa_output",
        "audit_summary",
        "audit_finding",
        "refinement_story",
        "refinement_prose",
        "notification",
        "generic",
    }
)

_KIND_INSTRUCTIONS: dict[str, str] = {
    "issue_description": (
        "Explain in plain English what this issue asks to build or fix and why. "
        "1-2 short sentences, plus up to 3 tiny bullets only if there are distinct deliverables."
    ),
    "issue_comment": (
        "Say what happened in this comment and whether a human needs to do anything. "
        "1-2 short sentences."
    ),
    "pr_comment": (
        "State whether the PR was approved, blocked, or needs fixes, and list only the concrete "
        "things that need fixing. 1-2 short sentences, plus up to 3 short bullets for fixes."
    ),
    "run_reason": (
        "Explain in 1-2 short, direct sentences why this run stopped, failed, or needs changes. "
        "No bullets unless there are 2+ separate blockers."
    ),
    "stage_output": (
        "Explain in 1-2 short sentences what this pipeline step did or decided. "
        "Skip internal JSON keys and boilerplate. Add up to 3 short bullets only for distinct issues found."
    ),
    "transcript": (
        "Give a 2-sentence plain-English recap of what the AI actually did during this turn "
        "(what it inspected, changed, or got stuck on). Ignore prompts and raw tool plumbing."
    ),
    "rework_feedback": (
        "Explain why the run had to retry and what broke. "
        "1 sentence summary plus 2-4 crisp bullets naming the concrete fixes needed."
    ),
    "review_findings": (
        "Summarize what the reviewer found and what needs to change in plain English. "
        "1-2 sentences plus up to 4 short bullets for concrete bugs or risks."
    ),
    "qa_output": (
        "Say which check or test failed (or passed) and the real cause in 1-2 plain sentences. "
        "Skip stack-trace noise and command boilerplate; add up to 3 bullets for distinct failures."
    ),
    "audit_summary": (
        "Give the honest bottom line of this codebase audit in 2 short sentences a human can act on."
    ),
    "audit_finding": (
        "Explain what is wrong, why it matters, and how to fix it in 2 plain sentences "
        "(plus up to 2 tiny bullets if needed). Cut all architecture jargon."
    ),
    "refinement_story": (
        "Explain what this drafted task will build or change for a user or developer in 1-2 plain "
        "sentences, plus up to 3 short bullets for key rules or edge cases."
    ),
    "refinement_prose": (
        "Distill this planning note, interview context, or lesson into 1-2 direct plain-English sentences "
        "(plus up to 3 short bullets if listing choices or rules)."
    ),
    "notification": (
        "Rewrite this alert into 1-2 short, crystal-clear sentences saying what broke and what needs attention."
    ),
    "generic": (
        "Rewrite this into 1-2 short, direct plain-English sentences a human can scan in 3 seconds."
    ),
}

_SYSTEM_PROMPT = """You rewrite noisy software-factory logs, AI reports, and specs into short, plain English for a human developer.

Hard rules — follow every one:
1. Sound like a sharp teammate sending a quick Slack message. Direct, concrete, normal words.
2. NEVER use AI-speak or corporate filler. Banned words and phrases:
   delve, robust, leverage, comprehensive, seamless, utilize, facilitate, streamline, holistic,
   pivotal, paramount, ensure that, it is worth noting, in summary, overall, key takeaway,
   based on the provided, this issue aims to, the system encountered, architectural alignment,
   addresses the issue by, furthermore, moreover, notably, actionable, mitigate, endeavor.
3. Start immediately with the point. No openers like "Summary:", "Here is a summary:", "TL;DR:", or "The report says".
4. No markdown formatting: no **bold**, no ## headings, no HTML comments, no backticks everywhere.
5. Keep specific names ONLY when they help a human act (a failing test name, file path, error, or PR/issue #). Drop noise, hashes, and boilerplate.
6. Keep "summary" to 1-2 short sentences (under 220 characters if possible). Use "bullets" ONLY when there are 2-4 distinct failures, fixes, or points; otherwise return an empty list [].
7. Return ONLY valid JSON with this exact shape:
{"summary": "short plain English sentence(s)", "bullets": ["optional short point"]}"""

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\n?|```")
_MD_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_MD_ALERT_RE = re.compile(r"^\s*>\s*\[![A-Z]+\]\s*$", re.MULTILINE)
_MD_BLOCKQUOTE_RE = re.compile(r"^\s*>\s?", re.MULTILINE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*|__([^_]+)__")
_MD_ITALIC_RE = re.compile(r"(?<!\w)\*([^*\n]+)\*(?!\w)")
_MD_HR_RE = re.compile(r"^\s*[-*_]{3,}\s*$", re.MULTILINE)
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$", re.MULTILINE)
_PREFIX_NOISE_RE = re.compile(
    r"^(?:External UAT requested changes\s*\([^)]*\)|"
    r"Merge gate requested changes\s*\([^)]*\)|"
    r"Requesting changes on PR #\d+\s*\(Issue #\d+\)|"
    r"Summary|TL;DR|Here(?:'s| is) (?:a |the )?(?:plain[- ]English )?summary|"
    r"In short|In summary|Overall)\s*[:—-]\s*",
    re.IGNORECASE,
)
_AI_SPEAK_INDICATORS_RE = re.compile(
    r"\b(?:delve|robust|leverage|comprehensive|seamless|utilize|facilitate|streamline|"
    r"holistic|architectural|invariants?|adversarial|frozen boundaries|wire contract|"
    r"conformance|remediation|escalation diagnostic|previous unresolved feedback)\b",
    re.IGNORECASE,
)
_MARKDOWN_NOISE_RE = re.compile(r"(?:<!--|```|^\s*#{1,6}\s|\*\*|^\s*\|.*\|)", re.MULTILINE)


def normalize_summary_kind(kind: str | None) -> SummaryKind:
    cleaned = (kind or "generic").strip().lower()
    if cleaned in VALID_SUMMARY_KINDS:
        return cleaned  # type: ignore[return-value]
    return "generic"


def compute_summary_cache_key(
    text: str,
    kind: str = "generic",
    context: str | None = None,
) -> str:
    """Compute a deterministic content hash key for persistent SQLite caching."""
    normalized_kind = normalize_summary_kind(kind)
    normalized_text = (text or "").strip()
    normalized_context = (context or "").strip()
    payload = f"{SUMMARY_PROMPT_VERSION}\n{normalized_kind}\n{normalized_context}\n{normalized_text}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _extract_json_digest(raw_text: str, kind: SummaryKind) -> str | None:
    """Convert raw JSON stage outputs or transcripts into concise plain text before summarizing."""
    stripped = raw_text.strip()
    if not stripped or stripped[0] not in "{[":
        return None
    try:
        parsed = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return None

    lines: list[str] = []
    if isinstance(parsed, dict):
        decision = parsed.get("decision") or parsed.get("verdict") or parsed.get("status")
        if isinstance(decision, str) and decision.strip():
            lines.append(f"Decision: {decision.strip()}")
        for key in (
            "summary",
            "plan_summary",
            "rationale",
            "reason",
            "blocked_reason",
            "error",
            "message",
            "build_brief",
        ):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                lines.append(val.strip())

        build_steps = parsed.get("build_steps")
        if isinstance(build_steps, list) and build_steps:
            step_titles = [
                str(s.get("title") or s.get("description") or "").strip()
                for s in build_steps
                if isinstance(s, dict)
            ]
            step_titles = [t for t in step_titles if t][:5]
            if step_titles:
                lines.append("Steps: " + "; ".join(step_titles))

        findings = parsed.get("findings")
        if isinstance(findings, list) and findings:
            for item in findings[:6]:
                if isinstance(item, dict):
                    sev = str(item.get("severity") or "").strip()
                    loc = str(item.get("file") or "").strip()
                    msg = str(item.get("message") or item.get("description") or "").strip()
                    if msg:
                        prefix = f"[{sev}] " if sev else ""
                        loc_part = f"{loc}: " if loc else ""
                        lines.append(f"- {prefix}{loc_part}{msg}")
                elif isinstance(item, str) and item.strip():
                    lines.append(f"- {item.strip()}")

        failures = parsed.get("failures")
        if isinstance(failures, list) and failures:
            for f in failures[:6]:
                f_str = str(f).strip()
                if f_str:
                    lines.append(f"- Failure: {f_str}")

        integrity = parsed.get("integrity_report")
        if isinstance(integrity, dict) and not integrity.get("passed", True):
            for v in (integrity.get("violations") or [])[:4]:
                if isinstance(v, dict):
                    lines.append(
                        f"- Integrity violation in {v.get('file', '?')}: {v.get('message', '')}"
                    )

        criteria = parsed.get("criteria_results")
        if isinstance(criteria, list) and criteria:
            failed_ac = [
                c for c in criteria if isinstance(c, dict) and not c.get("passed", True)
            ]
            if failed_ac:
                for c in failed_ac[:4]:
                    lines.append(
                        f"- Failed criterion: {c.get('criterion', '')} ({c.get('evidence', '')})"
                    )
            else:
                lines.append(f"All {len(criteria)} acceptance criteria passed.")

        cmd_ev = parsed.get("command_evidence")
        if isinstance(cmd_ev, list) and cmd_ev:
            for cmd in cmd_ev[:4]:
                if not isinstance(cmd, dict):
                    continue
                name = str(cmd.get("name") or cmd.get("command") or "check")
                code = cmd.get("exit_code")
                if code not in (0, None):
                    err_tail = str(cmd.get("stderr") or cmd.get("stdout") or "").strip()
                    err_snippet = err_tail[-400:] if len(err_tail) > 400 else err_tail
                    lines.append(f"- {name} failed (exit {code}): {err_snippet}")
                else:
                    lines.append(f"- {name} passed")

        if lines:
            return "\n".join(lines)
        # Compact fallback for arbitrary small dicts
        compact_pairs = []
        for k, v in list(parsed.items())[:10]:
            if isinstance(v, (str, int, float, bool)) and str(v).strip():
                compact_pairs.append(f"{k}: {str(v).strip()[:180]}")
        if compact_pairs:
            return "\n".join(compact_pairs)
        return None

    if isinstance(parsed, list):
        # Likely a transcript list of {role, content} messages.
        if kind == "transcript" or (
            parsed and isinstance(parsed[0], dict) and "role" in parsed[0]
        ):
            recap_parts: list[str] = []
            for msg in parsed:
                if not isinstance(msg, dict):
                    continue
                role = str(msg.get("role") or "").lower()
                if role == "system":
                    continue
                content = msg.get("content")
                if isinstance(content, list):
                    content = " ".join(str(c) for c in content)
                elif not isinstance(content, str):
                    content = json.dumps(content, ensure_ascii=False) if content else ""
                content = content.strip()
                if not content:
                    continue
                if role == "assistant":
                    recap_parts.append(f"Assistant: {content[:600]}")
                elif role == "tool":
                    # Only keep short error/outcome lines from tool outputs
                    if any(w in content.lower() for w in ("error", "fail", "exception", "traceback")):
                        recap_parts.append(f"Tool error: {content[:300]}")
                elif role == "user" and not recap_parts:
                    recap_parts.append(f"Task: {content[:300]}")
            if recap_parts:
                # Keep the beginning and the final messages where the conclusion lives.
                if len(recap_parts) > 8:
                    recap_parts = recap_parts[:2] + recap_parts[-6:]
                return "\n".join(recap_parts)
        return "\n".join(str(item)[:200] for item in parsed[:8])

    return None


def clean_raw_text_for_summarizer(
    raw_text: str,
    kind: SummaryKind = "generic",
    *,
    max_chars: int = 6000,
) -> str:
    """Strip HTML markers, markdown decoration, and JSON plumbing before summarizing."""
    if not raw_text or not raw_text.strip():
        return ""

    json_digest = _extract_json_digest(raw_text, kind)
    text = json_digest if json_digest is not None else raw_text

    text = _HTML_COMMENT_RE.sub("", text)
    text = _THINK_BLOCK_RE.sub("", text)
    text = _MD_ALERT_RE.sub("", text)
    text = _MD_TABLE_SEP_RE.sub("", text)
    text = _MD_HR_RE.sub("", text)
    text = _CODE_FENCE_RE.sub("", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _MD_BOLD_RE.sub(lambda m: m.group(1) or m.group(2) or "", text)
    text = _MD_ITALIC_RE.sub(r"\1", text)
    text = _MD_HEADING_RE.sub("", text)
    text = _MD_BLOCKQUOTE_RE.sub("", text)
    # Remove single backticks so paths/identifiers read cleanly without visual clutter.
    text = text.replace("`", "")

    cleaned_lines = [line.strip() for line in text.splitlines()]
    # Collapse repeated empty lines
    compact_lines: list[str] = []
    prev_blank = False
    for line in cleaned_lines:
        if not line:
            if not prev_blank and compact_lines:
                compact_lines.append("")
            prev_blank = True
        else:
            compact_lines.append(line)
            prev_blank = False

    cleaned = "\n".join(compact_lines).strip()
    cleaned = _PREFIX_NOISE_RE.sub("", cleaned).strip()

    if len(cleaned) > max_chars:
        head = int(max_chars * 0.7)
        tail = max_chars - head - 20
        cleaned = f"{cleaned[:head].rstrip()}\n[...]\n{cleaned[-tail:].lstrip()}"
    return cleaned


def is_already_human_readable(raw_text: str, cleaned_text: str, kind: SummaryKind) -> bool:
    """Return True when the text is already tiny and plain enough to skip an LLM call."""
    if not cleaned_text:
        return True
    if kind in {"stage_output", "transcript", "qa_output", "audit_finding"}:
        # Structured/log outputs benefit from LLM translation unless trivially tiny.
        if len(cleaned_text) <= 75 and "\n" not in cleaned_text and "{" not in raw_text:
            return not bool(_AI_SPEAK_INDICATORS_RE.search(cleaned_text))
        return False
    return (
        len(raw_text.strip()) <= 120
        and len(cleaned_text) <= 115
        and "\n" not in cleaned_text
        and not _MARKDOWN_NOISE_RE.search(raw_text)
        and not _AI_SPEAK_INDICATORS_RE.search(cleaned_text)
    )


def _truncate_sentence(text: str, max_len: int = 220) -> str:
    collapsed = " ".join(text.split()).strip()
    if len(collapsed) <= max_len:
        return collapsed
    # Prefer cutting at a sentence boundary within range.
    window = collapsed[:max_len]
    for sep in (". ", "! ", "? "):
        idx = window.rfind(sep)
        if idx >= max_len // 2:
            return window[: idx + 1].strip()
    # Otherwise cut at a word boundary.
    cut = window.rsplit(" ", 1)[0].rstrip(",;:-")
    return f"{cut}…"


def build_deterministic_fallback(
    raw_text: str,
    kind: SummaryKind = "generic",
) -> tuple[str, list[str]]:
    """Build a clean, concise fallback summary without calling any LLM.

    Used immediately while local summarization runs, when deferred during an active build,
    or if the local model endpoint is offline.
    """
    cleaned = clean_raw_text_for_summarizer(raw_text, kind, max_chars=2400)
    if not cleaned:
        return ("", [])

    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    bullets: list[str] = []
    prose_lines: list[str] = []

    skip_headers = {
        "problem / goal",
        "problem",
        "goal",
        "architecture & technical specification",
        "acceptance criteria",
        "previous unresolved feedback",
        "suspected vibefab factory bug",
        "non-goals",
        "invariants",
    }

    for ln in lines:
        low = ln.rstrip(":").lower()
        if low in skip_headers:
            continue
        if ln.startswith(("- ", "• ", "* ")) or re.match(r"^\d+\.\s+", ln):
            item = re.sub(r"^(?:[-•*]|\d+\.)\s+", "", ln).strip()
            if item and len(bullets) < 3:
                bullets.append(_truncate_sentence(item, 130))
        else:
            prose_lines.append(ln)

    if prose_lines:
        lead = " ".join(prose_lines[:2])
        summary = _truncate_sentence(lead, 210)
    elif bullets:
        summary = _truncate_sentence(bullets[0], 210)
        bullets = bullets[1:]
    else:
        summary = _truncate_sentence(cleaned, 210)

    # Don't duplicate the summary text inside bullets
    norm_summary = summary.lower().rstrip(".…")
    deduped_bullets = [
        b for b in bullets if b.lower().rstrip(".…") not in norm_summary
    ]
    return summary, deduped_bullets[:3]


def sanitize_human_output(summary: str, bullets: list[str]) -> tuple[str, list[str]]:
    """Strip accidental reasoning tags, markdown artifacts, and AI filler prefixes."""
    clean_sum = _THINK_BLOCK_RE.sub("", summary or "")
    clean_sum = _HTML_COMMENT_RE.sub("", clean_sum)
    clean_sum = _CODE_FENCE_RE.sub("", clean_sum)
    clean_sum = _MD_BOLD_RE.sub(lambda m: m.group(1) or m.group(2) or "", clean_sum)
    clean_sum = _MD_HEADING_RE.sub("", clean_sum)
    clean_sum = clean_sum.replace("`", "")
    clean_sum = " ".join(clean_sum.split()).strip()
    clean_sum = _PREFIX_NOISE_RE.sub("", clean_sum).strip()
    # Strip wrapping quotes if the model returned a quoted string
    if len(clean_sum) >= 2 and clean_sum[0] == clean_sum[-1] and clean_sum[0] in {'"', "'"}:
        clean_sum = clean_sum[1:-1].strip()
    clean_sum = _truncate_sentence(clean_sum, 320)

    clean_bullets: list[str] = []
    seen: set[str] = set()
    for raw_b in bullets:
        b = _THINK_BLOCK_RE.sub("", str(raw_b or ""))
        b = _MD_BOLD_RE.sub(lambda m: m.group(1) or m.group(2) or "", b)
        b = b.replace("`", "")
        b = re.sub(r"^(?:[-•*]|\d+\.)\s+", "", " ".join(b.split())).strip()
        if not b:
            continue
        b = _truncate_sentence(b, 160)
        key = b.lower()
        if key not in seen and key not in clean_sum.lower():
            seen.add(key)
            clean_bullets.append(b)
        if len(clean_bullets) >= 4:
            break

    return clean_sum, clean_bullets


def _parse_llm_summary_response(raw_content: str) -> tuple[str, list[str]]:
    """Parse JSON `{summary, bullets}` from a local model, tolerating fences or plain prose."""
    cleaned = _THINK_BLOCK_RE.sub("", raw_content or "").strip()
    if not cleaned:
        return "", []

    # Try fenced JSON block or direct JSON object extraction.
    json_candidate = cleaned
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL | re.IGNORECASE)
    if fence_match:
        json_candidate = fence_match.group(1).strip()
    elif "{" in cleaned and "}" in cleaned:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if end > start:
            json_candidate = cleaned[start : end + 1]

    try:
        data = json.loads(json_candidate)
        if isinstance(data, dict):
            summary_val = str(data.get("summary") or "").strip()
            bullets_raw = data.get("bullets")
            bullets_val = (
                [str(b).strip() for b in bullets_raw if str(b).strip()]
                if isinstance(bullets_raw, list)
                else []
            )
            if summary_val:
                return sanitize_human_output(summary_val, bullets_val)
    except (json.JSONDecodeError, ValueError):
        pass

    # Fallback: parse plain lines if the local model didn't return JSON.
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    prose: list[str] = []
    bullets: list[str] = []
    for ln in lines:
        if ln.startswith(("- ", "• ", "* ")) or re.match(r"^\d+\.\s+", ln):
            bullets.append(ln)
        else:
            prose.append(ln)
    summary_text = " ".join(prose) if prose else (bullets[0] if bullets else cleaned)
    if not prose and bullets:
        bullets = bullets[1:]
    return sanitize_human_output(summary_text, bullets)


def _build_demo_summary(raw_text: str, kind: SummaryKind) -> tuple[str, list[str]]:
    """Produce realistic, conversational plain-English summaries for `--demo` mode."""
    summary, bullets = build_deterministic_fallback(raw_text, kind)
    if not summary:
        return ("Nothing to summarize here.", [])
    # Lightly rewrite stiff demo phrases into plain conversational English.
    replacements = (
        ("Exceeded maximum rework cycles", "Hit the retry limit"),
        ("Target repository does not yet contain", "Missing required code in the repo:"),
        ("External UAT requested changes", "Merge review asked for changes"),
        ("Merge gate approved", "Approved and merged"),
        ("Implemented ", "Built "),
        ("Initial ", "First pass of "),
    )
    for old, new in replacements:
        summary = summary.replace(old, new)
    return sanitize_human_output(summary, bullets)


class HumanSummarizerService:
    """Thread-safe local-model summarizer with SQLite caching, dedup, and GPU deferral."""

    def __init__(
        self,
        *,
        audit: AuditStore,
        config_provider: Callable[[], FactoryConfig],
        worker_busy_provider: Callable[[], bool] | None = None,
        gateway: LLMGateway | None = None,
        demo_mode: bool = False,
    ) -> None:
        self._audit = audit
        self._config_provider = config_provider
        self._worker_busy_provider = worker_busy_provider or (lambda: False)
        self._gateway: LLMGateway = gateway or LiteLLMGateway()
        self._demo_mode = demo_mode
        # Serialize local summarization calls (1 at a time) so we never flood local VRAM.
        self._llm_semaphore = threading.Semaphore(1)
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}

    def get_status(self) -> dict[str, Any]:
        cfg = self._config_provider()
        try:
            model_cfg = cfg.resolve_summarizer_model_config()
            model_name = "demo-local-summarizer" if self._demo_mode else model_cfg.model
        except Exception:  # noqa: BLE001
            model_name = "openai/local-model"
        return {
            "enabled": bool(cfg.summarizer.enabled),
            "model": model_name,
            "defer_when_worker_busy": bool(cfg.summarizer.defer_when_worker_busy),
            "prompt_version": SUMMARY_PROMPT_VERSION,
        }

    def lookup_batch(self, items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Fast SQLite cache lookup + deterministic fallback for a batch of UI text blocks."""
        prepared: list[tuple[str, str, SummaryKind, str]] = []
        keys_to_query: list[str] = []

        for raw_item in items[:200]:
            text = str(raw_item.get("text") or "")
            kind = normalize_summary_kind(raw_item.get("kind"))
            context = str(raw_item.get("context") or "")
            key = compute_summary_cache_key(text, kind, context)
            prepared.append((key, text, kind, context))
            if text.strip():
                keys_to_query.append(key)

        cached_map = self._audit.get_human_summaries_batch(keys_to_query)
        cfg = self._config_provider()
        worker_busy = bool(self._worker_busy_provider())

        out: dict[str, dict[str, Any]] = {}
        for key, text, kind, _context in prepared:
            if not text.strip():
                out[key] = {
                    "cache_key": key,
                    "status": "passthrough",
                    "summary": "",
                    "bullets": [],
                    "fallback": "",
                    "fallback_bullets": [],
                    "model": "",
                    "cached": False,
                }
                continue

            cached = cached_map.get(key)
            if cached is not None:
                out[key] = {
                    "cache_key": key,
                    "status": "ready",
                    "summary": cached["summary"],
                    "bullets": cached["bullets"],
                    "fallback": cached["summary"],
                    "fallback_bullets": cached["bullets"],
                    "model": cached["model"],
                    "cached": True,
                }
                continue

            cleaned = clean_raw_text_for_summarizer(
                text, kind, max_chars=cfg.summarizer.max_input_chars
            )
            fallback_summary, fallback_bullets = build_deterministic_fallback(text, kind)
            if is_already_human_readable(text, cleaned, kind):
                out[key] = {
                    "cache_key": key,
                    "status": "passthrough",
                    "summary": cleaned,
                    "bullets": [],
                    "fallback": cleaned,
                    "fallback_bullets": [],
                    "model": "",
                    "cached": False,
                }
            elif not cfg.summarizer.enabled:
                out[key] = {
                    "cache_key": key,
                    "status": "disabled",
                    "summary": fallback_summary,
                    "bullets": fallback_bullets,
                    "fallback": fallback_summary,
                    "fallback_bullets": fallback_bullets,
                    "model": "",
                    "cached": False,
                }
            elif worker_busy and cfg.summarizer.defer_when_worker_busy:
                out[key] = {
                    "cache_key": key,
                    "status": "deferred",
                    "summary": fallback_summary,
                    "bullets": fallback_bullets,
                    "fallback": fallback_summary,
                    "fallback_bullets": fallback_bullets,
                    "model": "",
                    "cached": False,
                }
            else:
                out[key] = {
                    "cache_key": key,
                    "status": "missing",
                    "summary": "",
                    "bullets": [],
                    "fallback": fallback_summary,
                    "fallback_bullets": fallback_bullets,
                    "model": "",
                    "cached": False,
                }
        return out

    def summarize(
        self,
        *,
        text: str,
        kind: str = "generic",
        context: str | None = None,
        force: bool = False,
        regenerate: bool = False,
    ) -> dict[str, Any]:
        """Summarize one UI text block using the local model, with SQLite cache and GPU deferral."""
        normalized_kind = normalize_summary_kind(kind)
        normalized_context = (context or "").strip()
        cache_key = compute_summary_cache_key(text, normalized_kind, normalized_context)
        cfg = self._config_provider()

        if not (text or "").strip():
            return {
                "cache_key": cache_key,
                "status": "passthrough",
                "summary": "",
                "bullets": [],
                "fallback": "",
                "fallback_bullets": [],
                "model": "",
                "cached": False,
            }

        cleaned = clean_raw_text_for_summarizer(
            text, normalized_kind, max_chars=cfg.summarizer.max_input_chars
        )
        fallback_summary, fallback_bullets = build_deterministic_fallback(text, normalized_kind)

        if not regenerate and is_already_human_readable(text, cleaned, normalized_kind):
            return {
                "cache_key": cache_key,
                "status": "passthrough",
                "summary": cleaned,
                "bullets": [],
                "fallback": cleaned,
                "fallback_bullets": [],
                "model": "",
                "cached": False,
            }

        if regenerate:
            self._audit.delete_human_summary(cache_key)
        else:
            cached = self._audit.get_human_summary(cache_key)
            if cached is not None:
                return {
                    "cache_key": cache_key,
                    "status": "ready",
                    "summary": cached["summary"],
                    "bullets": cached["bullets"],
                    "fallback": fallback_summary,
                    "fallback_bullets": fallback_bullets,
                    "model": cached["model"],
                    "cached": True,
                }

        if not cfg.summarizer.enabled:
            return {
                "cache_key": cache_key,
                "status": "disabled",
                "summary": fallback_summary,
                "bullets": fallback_bullets,
                "fallback": fallback_summary,
                "fallback_bullets": fallback_bullets,
                "model": "",
                "cached": False,
            }

        if self._worker_busy_provider() and cfg.summarizer.defer_when_worker_busy and not force:
            return {
                "cache_key": cache_key,
                "status": "deferred",
                "summary": fallback_summary,
                "bullets": fallback_bullets,
                "fallback": fallback_summary,
                "fallback_bullets": fallback_bullets,
                "model": "",
                "cached": False,
            }

        # Single-flight deduplication per cache_key so identical visible text only invokes LLM once.
        with self._inflight_lock:
            existing_event = self._inflight.get(cache_key)
            if existing_event is None:
                my_event = threading.Event()
                self._inflight[cache_key] = my_event
                is_owner = True
            else:
                my_event = existing_event
                is_owner = False

        if not is_owner:
            my_event.wait(timeout=max(5, cfg.summarizer.timeout_seconds))
            cached = self._audit.get_human_summary(cache_key)
            if cached is not None:
                return {
                    "cache_key": cache_key,
                    "status": "ready",
                    "summary": cached["summary"],
                    "bullets": cached["bullets"],
                    "fallback": fallback_summary,
                    "fallback_bullets": fallback_bullets,
                    "model": cached["model"],
                    "cached": True,
                }
            return {
                "cache_key": cache_key,
                "status": "error",
                "summary": fallback_summary,
                "bullets": fallback_bullets,
                "fallback": fallback_summary,
                "fallback_bullets": fallback_bullets,
                "model": "",
                "cached": False,
                "error": "Concurrent summary request did not populate cache.",
            }

        try:
            if self._demo_mode:
                demo_summary, demo_bullets = _build_demo_summary(text, normalized_kind)
                saved = self._audit.save_human_summary(
                    cache_key,
                    kind=normalized_kind,
                    prompt_version=SUMMARY_PROMPT_VERSION,
                    model="demo-local-summarizer",
                    summary=demo_summary,
                    bullets=demo_bullets,
                    source_chars=len(text),
                )
                return {
                    "cache_key": cache_key,
                    "status": "ready",
                    "summary": saved["summary"],
                    "bullets": saved["bullets"],
                    "fallback": fallback_summary,
                    "fallback_bullets": fallback_bullets,
                    "model": saved["model"],
                    "cached": False,
                }

            with self._llm_semaphore:
                # Re-check busy status after waiting in the semaphore queue (unless forced).
                if (
                    self._worker_busy_provider()
                    and cfg.summarizer.defer_when_worker_busy
                    and not force
                ):
                    return {
                        "cache_key": cache_key,
                        "status": "deferred",
                        "summary": fallback_summary,
                        "bullets": fallback_bullets,
                        "fallback": fallback_summary,
                        "fallback_bullets": fallback_bullets,
                        "model": "",
                        "cached": False,
                    }

                model_cfg = cfg.resolve_summarizer_model_config()
                kind_hint = _KIND_INSTRUCTIONS.get(normalized_kind, _KIND_INSTRUCTIONS["generic"])
                user_parts = [f"Task: {kind_hint}"]
                if normalized_context:
                    user_parts.append(f"Context: {normalized_context}")
                user_parts.append(f"Text to rewrite:\n{cleaned}")
                messages = [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": "\n\n".join(user_parts)},
                ]

                response = self._gateway.complete(
                    RoleName.SUMMARIZER,
                    model_cfg,
                    messages,
                )
                parsed_summary, parsed_bullets = _parse_llm_summary_response(response.content)
                if not parsed_summary:
                    parsed_summary, parsed_bullets = fallback_summary, fallback_bullets

                saved = self._audit.save_human_summary(
                    cache_key,
                    kind=normalized_kind,
                    prompt_version=SUMMARY_PROMPT_VERSION,
                    model=model_cfg.model,
                    summary=parsed_summary,
                    bullets=parsed_bullets,
                    source_chars=len(text),
                )
                return {
                    "cache_key": cache_key,
                    "status": "ready",
                    "summary": saved["summary"],
                    "bullets": saved["bullets"],
                    "fallback": fallback_summary,
                    "fallback_bullets": fallback_bullets,
                    "model": saved["model"],
                    "cached": False,
                }
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Local human summarizer failed for kind=%s key=%s: %s",
                normalized_kind,
                cache_key,
                exc,
            )
            return {
                "cache_key": cache_key,
                "status": "error",
                "summary": fallback_summary,
                "bullets": fallback_bullets,
                "fallback": fallback_summary,
                "fallback_bullets": fallback_bullets,
                "model": "",
                "cached": False,
                "error": str(exc),
            }
        finally:
            with self._inflight_lock:
                self._inflight.pop(cache_key, None)
            my_event.set()
