"""Deterministic closed-loop lesson store and harvester (0 LLM tokens).

Extracts recurring failure patterns and invariants from recent Merge Gate rejections,
local/adversarial Security Review rejections, and System Audit critical/high findings in
`AuditStore` (`audit.sqlite`), persists them per target repo under
`<state_dir>/lessons/<repo_slug>.json`, merges optional checked-in `.vibefab/lessons.md`,
and renders a compact, strictly bounded bullet list for prompt injection.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from vibefab.audit import AuditStore
    from vibefab.config import FactoryConfig

logger = logging.getLogger(__name__)

LESSONS_STORE_VERSION = 1
DEFAULT_MAX_LESSON_ITEMS = 12
DEFAULT_MAX_LESSON_CHARS = 1800
STANDING_LESSONS_HEADING = "## Standing Repo Lessons (Avoid Recurring Merge-Gate Rejections)"

_NON_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_WHITESPACE_RE = re.compile(r"\s+")
_WORD_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_LINE_REF_RE = re.compile(r"\b(?:line\s+\d+|L\d+(?:-L?\d+)?|:\d+(?::\d+)?)\b", re.IGNORECASE)
_ISSUE_PR_REF_RE = re.compile(r"(?:issue|pr|#)\s*#?\d+", re.IGNORECASE)
_HEX_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b", re.IGNORECASE)
_BULLET_PREFIX_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_CATEGORY_TAG_RE = re.compile(r"^\[([a-z0-9_-]+)\]\s*", re.IGNORECASE)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "when",
        "where",
        "must",
        "should",
        "ensure",
        "avoid",
        "missing",
        "invalid",
        "error",
        "failed",
        "failure",
        "issue",
        "code",
        "file",
        "line",
        "check",
        "test",
        "tests",
        "does",
        "not",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "can",
        "may",
        "will",
        "all",
        "any",
        "but",
        "use",
        "using",
        "used",
        "without",
        "before",
        "after",
        "only",
        "also",
        "still",
    }
)

_MERGE_ROLES: frozenset[str] = frozenset({"merge", "external_uat"})
_SECURITY_ROLES: frozenset[str] = frozenset(
    {
        "security_review",
        "security_reviewer",
        "adversarial_security",
        "adversarial_security_review",
    }
)
_REJECT_DECISIONS: frozenset[str] = frozenset({"request_changes", "reject", "fail"})


class StandingLesson(BaseModel):
    """A single normalized, deduplicated repo lesson/invariant."""

    id: str
    category: str
    pattern_key: str
    rule: str
    occurrences: int = 1
    last_seen: str = ""
    sources: list[str] = Field(default_factory=list)
    sample_files: list[str] = Field(default_factory=list)
    pinned: bool = False


class RepoLessonsSnapshot(BaseModel):
    """Persisted repo-scoped lessons payload stored at `<state_dir>/lessons/<repo_slug>.json`."""

    version: int = LESSONS_STORE_VERSION
    target_repo: str
    updated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    completed_merge_gates_seen: int = 0
    completed_system_audits_seen: int = 0
    lessons: list[StandingLesson] = Field(default_factory=list)


@dataclass(frozen=True)
class _CanonicalPattern:
    category: str
    pattern_key: str
    rule: str
    patterns: tuple[re.Pattern[str], ...]


def _rx(*exprs: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(expr, re.IGNORECASE) for expr in exprs)


_CANONICAL_PATTERNS: tuple[_CanonicalPattern, ...] = (
    _CanonicalPattern(
        category="security_concurrency",
        pattern_key="toctou_await_race",
        rule=(
            "Avoid TOCTOU / check-then-act races across `.await` or unlocked boundaries; "
            "validate and mutate state inside a single atomic transaction or lock scope."
        ),
        patterns=_rx(
            r"\btoctou\b",
            r"check[\s-]+then[\s-]+act",
            r"across\s+`?\.?await`?",
            r"held\s+across\s+`?\.?await`?",
            r"non[\s-]+transactional\s+(?:lock|check|read|update|boundary)",
            r"race\s+condition.*(?:await|lock|transaction|check)",
            r"time[\s-]+of[\s-]+check",
        ),
    ),
    _CanonicalPattern(
        category="security_concurrency",
        pattern_key="replay_revocation_race",
        rule=(
            "Reject replayed tokens/nonces and revoked or superseded key generations atomically "
            "at verification time, including under concurrent requests."
        ),
        patterns=_rx(
            r"\breplay(?:ed|ing)?\b.*(?:token|nonce|race|attack|request|accept|window|session)",
            r"\brevocat(?:ion|ed)\b.*(?:race|accept|bypass|stale|check|key|token|session)",
            r"superseded\s+(?:key|generation|credential|token|session)",
            r"stale\s+(?:key\s+)?generation",
            r"\bnonce\s+reuse\b",
            r"concurrent.*(?:revok|replay|superseded)",
        ),
    ),
    _CanonicalPattern(
        category="security_concurrency",
        pattern_key="lock_order_deadlock",
        rule=(
            "Enforce a consistent lock acquisition order and avoid holding synchronous locks "
            "across blocking I/O or `.await` points."
        ),
        patterns=_rx(
            r"lock[\s-]+order\s+inversion",
            r"\bdeadlock\b",
            r"std::sync::(?:mutex|rwlock).*await",
            r"blocking\s+lock\s+across\s+await",
        ),
    ),
    _CanonicalPattern(
        category="security_dos",
        pattern_key="unbounded_read_oom",
        rule=(
            "Enforce explicit size caps on HTTP bodies, stream/file reads, collections, and "
            "decompression before buffering or decoding (prevent OOM DoS)."
        ),
        patterns=_rx(
            r"\bunbounded\b.*(?:read|body|http|memory|alloc|buffer|collection|vec|stream|payload|size|growth|map|cache)",
            r"\boom\b.*(?:dos|exhaust|read|body|memory|alloc)",
            r"memory\s+exhaustion",
            r"(?:missing|no|without)\s+(?:body|size|payload|frame|read|allocation)\s+limit",
            r"\bread_to_end\b|\bread_to_string\b",
            r"(?:zip|decompression)\s+bomb",
            r"pre[\s-]+auth.*(?:memory|oom|alloc|body)\s+dos",
        ),
    ),
    _CanonicalPattern(
        category="security_dos",
        pattern_key="preauth_cpu_kdf_dos",
        rule=(
            "Validate and bound KDF cost parameters (Argon2/scrypt/PBKDF2) and expensive "
            "pre-auth parsing/crypto work before executing CPU-heavy operations."
        ),
        patterns=_rx(
            r"pre[\s-]+auth.*(?:cpu|kdf|dos|exhaust)",
            r"(?:argon2|scrypt|pbkdf2|kdf).*(?:bound|cap|limit|cost|unbounded|dos)",
            r"cpu\s+exhaustion",
            r"regex\s+backtracking|\bredos\b",
        ),
    ),
    _CanonicalPattern(
        category="security_http_ssrf",
        pattern_key="http_redirect_ssrf",
        rule=(
            "Disable default HTTP redirect following (e.g. `Policy::none()` / "
            "`follow_redirects=False`) and validate outbound targets against SSRF and "
            "cross-host credential leakage."
        ),
        patterns=_rx(
            r"(?:default\s+)?http\s+redirect",
            r"follow(?:ing)?\s+redirects?",
            r"redirect\s+policy|policy::none|follow_redirects|allow_redirects",
            r"\bssrf\b",
            r"credential\s+leakage\s+across\s+hosts",
            r"authorization\s+header.*redirect",
        ),
    ),
    _CanonicalPattern(
        category="security_auth_fail_open",
        pattern_key="fail_open_fallback",
        rule=(
            "Fail closed whenever strict auth, authorization, or isolation is configured; "
            "never fall back to permissive or unauthenticated defaults on error."
        ),
        patterns=_rx(
            r"fail[\s-]+open",
            r"strict\s+(?:isolation|auth|mode).*fallback",
            r"fallback.*(?:permissive|unauthenticated|bypass|insecure|disable)",
            r"auth(?:entication|orization)?\s+bypass",
            r"broken\s+access\s+control",
            r"missing\s+auth(?:entication|orization)?\s+(?:check|guard|middleware)",
        ),
    ),
    _CanonicalPattern(
        category="security_auth_fail_open",
        pattern_key="secret_hygiene_zeroize",
        rule=(
            "Wrap keys/tokens/secrets in zeroizing, redacted types; avoid unzeroized heap copies, "
            "secrets held across `.await`, or logging credentials."
        ),
        patterns=_rx(
            r"\bzeroiz(?:e|ation|ing)\b",
            r"(?:secret|token|key|password|credential).*(?:debug|display|log|trace|leak)",
            r"hardcoded\s+(?:secret|token|password|credential|key)",
            r"unzeroized\s+(?:copy|buffer|heap|key|secret)",
        ),
    ),
    _CanonicalPattern(
        category="security_auth_fail_open",
        pattern_key="crypto_aad_domain_binding",
        rule=(
            "Bind all protocol/version/tenant/header metadata into AEAD AAD, HKDF info/salt, "
            "or signed transcripts with strict domain separation."
        ),
        patterns=_rx(
            r"\baad\b.*(?:bind|missing|malleab|header|metadata|tenant)",
            r"unknown\s+key[\s-]+share|\buks\b",
            r"key[\s-]+substitution|algorithm\s+confusion|domain\s+separation",
            r"verify_strict",
        ),
    ),
    _CanonicalPattern(
        category="cross_platform_cfg",
        pattern_key="cfg_unused_import_clippy",
        rule=(
            "Guard platform- or feature-specific imports, helpers, and tests with matching "
            "`#[cfg(...)]` attributes so non-default targets compile without unused-import or "
            "clippy errors."
        ),
        patterns=_rx(
            r"#\[cfg\(",
            r"conditional[\s-]+compil",
            r"unused\s+import.*(?:cfg|target|platform|windows|macos|linux|unix|wasm|feature)",
            r"(?:cfg|target|platform|windows|macos|linux|unix|wasm|feature).*unused\s+import",
            r"cross[\s-]+(?:platform|target).*(?:clippy|compile|build|unused|dead_code|import)",
            r"dead[\s_]+code.*(?:cfg|target|platform|feature)",
            r"target_(?:os|arch|family|env)",
        ),
    ),
    _CanonicalPattern(
        category="parity_conformance",
        pattern_key="conformance_parity_stubs",
        rule=(
            "Maintain full conformance test parity across all backends; never carve out shared "
            "tests, leave production stubs (`todo!`/`unimplemented!`), or silently skip checks."
        ),
        patterns=_rx(
            r"conformance\s+(?:carve[\s-]+out|parity|suite|drift|mismatch)",
            r"backend\s+parity",
            r"production\s+stub|\bunimplemented!\b|\btodo!\b",
            r"silent(?:ly)?\s+skip(?:ped|ping)?",
        ),
    ),
    _CanonicalPattern(
        category="api_contract",
        pattern_key="wire_api_contract",
        rule=(
            "Verify HTTP status codes, OpenAPI/JSON schemas, error payloads, and caller wiring "
            "end-to-end against every issue Acceptance Criterion."
        ),
        patterns=_rx(
            r"\bopenapi\b.*(?:drift|mismatch|missing|schema|spec)",
            r"(?:wire|api|error|response)\s+contract",
            r"status\s+code\s+(?:mismatch|wrong|ignored|unchecked)",
            r"unmet\s+acceptance\s+criteri",
            r"not\s+wired|unwired\s+(?:route|endpoint|handler|module)",
        ),
    ),
)

_AUDIT_CATEGORY_MAP: dict[str, str] = {
    "adversarial_security": "security_auth_fail_open",
    "conformance_parity": "parity_conformance",
    "integration_drift": "api_contract",
    "protocol_reality": "api_contract",
    "test_hygiene": "parity_conformance",
    "architecture": "api_contract",
}


def repo_slug(target_repo: str) -> str:
    """Return a filesystem-safe slug for a `owner/repo` identifier."""
    cleaned = _NON_SLUG_RE.sub("_", (target_repo or "default").strip()).strip("_")
    return cleaned or "default"


def lessons_store_path(state_dir: Path, target_repo: str) -> Path:
    """Return `<state_dir>/lessons/<repo_slug>.json`."""
    return state_dir / "lessons" / f"{repo_slug(target_repo)}.json"


def _make_lesson_id(category: str, pattern_key: str) -> str:
    digest = hashlib.sha256(f"{category}:{pattern_key}".encode()).hexdigest()[:10]
    return f"les-{digest}"


def _clean_text(text: str, max_len: int = 180) -> str:
    collapsed = _WHITESPACE_RE.sub(" ", str(text or "")).strip()
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip(" ,;:-") + "…"


def _fallback_category(
    text: str,
    *,
    source: str = "",
    audit_category: str = "",
) -> str:
    low = text.lower()
    if any(k in low for k in ("race", "lock", "await", "concurrent", "atomic", "toctou", "replay")):
        return "security_concurrency"
    if any(k in low for k in ("oom", "unbounded", "dos", "memory", "exhaustion", "limit", "bomb")):
        return "security_dos"
    if any(k in low for k in ("redirect", "ssrf", "outbound", "url")):
        return "security_http_ssrf"
    if any(k in low for k in ("cfg(", "target_os", "cross-platform", "unused import", "clippy")):
        return "cross_platform_cfg"
    if any(k in low for k in ("conformance", "parity", "stub", "skip")):
        return "parity_conformance"
    if any(k in low for k in ("openapi", "schema", "endpoint", "status code", "contract", "acceptance")):
        return "api_contract"
    if audit_category and audit_category in _AUDIT_CATEGORY_MAP:
        return _AUDIT_CATEGORY_MAP[audit_category]
    if source == "security_review":
        return "security_auth_fail_open"
    return "general"


def _normalize_fallback_pattern(text: str) -> tuple[str, str]:
    """Build a deterministic `(pattern_key, concise_rule)` for an unmatched defect description."""
    stripped = _LINE_REF_RE.sub("", text)
    stripped = _ISSUE_PR_REF_RE.sub("", stripped)
    stripped = _HEX_SHA_RE.sub("", stripped)
    stripped = _clean_text(stripped, max_len=165)

    tokens = [
        tok
        for tok in _WORD_TOKEN_RE.findall(stripped.lower())
        if len(tok) >= 3 and tok not in _STOPWORDS
    ]
    # Deduplicate while preserving order, then sort the top signal tokens so minor wording shifts
    # in repeated rejections collapse to the same key.
    unique_tokens = list(dict.fromkeys(tokens))[:8]
    if unique_tokens:
        key_seed = "_".join(sorted(unique_tokens))
        digest = hashlib.sha256(key_seed.encode("utf-8")).hexdigest()[:8]
        pattern_key = f"custom_{'_'.join(unique_tokens[:4])}_{digest}"[:64]
    else:
        digest = hashlib.sha256(stripped.lower().encode("utf-8")).hexdigest()[:10]
        pattern_key = f"custom_{digest}"
    return pattern_key, stripped


def classify_finding(
    text: str,
    *,
    suggestion: str = "",
    source: str = "",
    audit_category: str = "",
) -> tuple[str, str, str]:
    """Classify a defect description into `(category, pattern_key, canonical_rule)` deterministically."""
    combined = f"{text or ''} {suggestion or ''}".strip()
    if not combined:
        return "", "", ""
    for entry in _CANONICAL_PATTERNS:
        if any(rx.search(combined) for rx in entry.patterns):
            return entry.category, entry.pattern_key, entry.rule

    base_rule = (suggestion or "").strip() if len((suggestion or "").strip()) >= 24 else (text or "").strip()
    if not base_rule:
        base_rule = combined
    category = _fallback_category(combined, source=source, audit_category=audit_category)
    pattern_key, concise_rule = _normalize_fallback_pattern(base_rule)
    return category, pattern_key, concise_rule


def _load_structured_output(transcript_path: str) -> dict[str, Any]:
    if not transcript_path:
        return {}
    path = Path(transcript_path)
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(loaded, dict) and isinstance(loaded.get("structured_output"), dict):
        return dict(loaded["structured_output"])
    return {}


def _extract_event_observations(
    *,
    source: str,
    structured_output: dict[str, Any],
    created_at: str,
) -> list[tuple[str, str, str, str]]:
    """Extract `(text, suggestion, file_path, timestamp)` tuples from a rejection event payload."""
    if not structured_output:
        return []
    # Skip operational git main-drift deferrals — they are not code defect lessons.
    if structured_output.get("main_drift"):
        return []

    raw_verdict = structured_output.get("verdict")
    verdict: dict[str, Any] = raw_verdict if isinstance(raw_verdict, dict) else {}
    findings_raw = verdict.get("findings") if isinstance(verdict.get("findings"), list) else structured_output.get("findings")

    observations: list[tuple[str, str, str, str]] = []
    if isinstance(findings_raw, list) and findings_raw:
        # Prefer critical/major findings; ignore minor cosmetic nits.
        blocking = [
            item
            for item in findings_raw
            if isinstance(item, dict)
            and str(item.get("severity") or "major").strip().lower() in {"critical", "high", "major"}
        ]
        selected = blocking if blocking else [
            item
            for item in findings_raw
            if isinstance(item, dict)
            and str(item.get("severity") or "").strip().lower() != "minor"
        ]
        for item in selected:
            msg = str(item.get("message") or "").strip()
            sugg = str(item.get("suggestion") or "").strip()
            file_path = str(item.get("file") or "").strip()
            if msg or sugg:
                observations.append((msg, sugg, file_path, created_at))

    # For Merge Gate rejections without structured findings, inspect failed criteria or summary/feedback.
    if not observations:
        criteria_raw = verdict.get("criteria_results") or structured_output.get("criteria_results")
        if isinstance(criteria_raw, list):
            for crit in criteria_raw:
                if isinstance(crit, dict) and crit.get("passed") is False:
                    crit_text = str(crit.get("criterion") or "").strip()
                    evidence = str(crit.get("evidence") or "").strip()
                    combined = f"{crit_text}: {evidence}".strip(": ")
                    if combined:
                        observations.append((combined, "", "", created_at))

    if not observations:
        for container in (verdict, structured_output):
            for key in ("feedback", "summary", "reason"):
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    observations.append((val.strip(), "", "", created_at))
                    return observations

    return observations


def _sort_lessons(lessons: list[StandingLesson]) -> list[StandingLesson]:
    """Deterministically rank lessons: pinned first, then highest occurrences, then most recent."""
    ordered = sorted(lessons, key=lambda item: (item.category, item.pattern_key, item.id))
    ordered.sort(key=lambda item: item.last_seen or "", reverse=True)
    ordered.sort(key=lambda item: item.occurrences, reverse=True)
    ordered.sort(key=lambda item: 1 if item.pinned else 0, reverse=True)
    return ordered


def count_completed_merge_gates(audit: AuditStore, target_repo: str) -> int:
    """Count completed non-error Merge Gate events in `AuditStore` for `target_repo`."""
    with audit._connect() as conn:  # noqa: SLF001
        if target_repo:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM role_events re
                JOIN runs r ON r.run_id = re.run_id
                WHERE lower(r.target_repo) = lower(?)
                  AND lower(re.role) IN ('merge', 'external_uat')
                  AND lower(COALESCE(re.decision, '')) NOT IN ('', 'error')
                """,
                (target_repo,),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM role_events
                WHERE lower(role) IN ('merge', 'external_uat')
                  AND lower(COALESCE(decision, '')) NOT IN ('', 'error')
                """,
            ).fetchone()
    return int(row["cnt"]) if row is not None else 0


def count_completed_system_audits(audit: AuditStore, target_repo: str) -> int:
    """Count completed System Audits in `AuditStore` for `target_repo`."""
    with audit._connect() as conn:  # noqa: SLF001
        if target_repo:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM system_audits
                WHERE lower(target_repo) = lower(?)
                  AND lower(status) = 'completed'
                """,
                (target_repo,),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM system_audits
                WHERE lower(status) = 'completed'
                """,
            ).fetchone()
    return int(row["cnt"]) if row is not None else 0


def harvest_recurring_lessons(
    audit: AuditStore,
    target_repo: str,
    *,
    state_dir: Path | None = None,
    max_runs: int = 200,
    max_audits: int = 20,
    min_occurrences: int = 1,
    max_lessons: int = 30,
    persist: bool = False,
) -> list[StandingLesson]:
    """Deterministically extract and deduplicate recurring lessons from `AuditStore`.

    Inspects:
    1. Merge Gate rejections (`role in {merge, external_uat}`, `decision="request_changes"`).
    2. Local & adversarial Security Review rejections (`decision in {reject, request_changes}`).
    3. Completed System Audit `critical` and `high` findings.

    Zero LLM calls — runs in milliseconds and optionally persists to
    `<state_dir>/lessons/<repo_slug>.json`.
    """
    buckets: dict[tuple[str, str], StandingLesson] = {}

    def _record_observation(
        *,
        text: str,
        suggestion: str,
        file_path: str,
        timestamp: str,
        source: str,
        audit_category: str = "",
    ) -> None:
        category, pattern_key, rule = classify_finding(
            text,
            suggestion=suggestion,
            source=source,
            audit_category=audit_category,
        )
        if not category or not pattern_key or not rule:
            return
        key = (category, pattern_key)
        existing = buckets.get(key)
        if existing is None:
            buckets[key] = StandingLesson(
                id=_make_lesson_id(category, pattern_key),
                category=category,
                pattern_key=pattern_key,
                rule=rule,
                occurrences=1,
                last_seen=timestamp,
                sources=[source] if source else [],
                sample_files=[file_path] if file_path else [],
                pinned=False,
            )
            return
        existing.occurrences += 1
        if timestamp and (not existing.last_seen or timestamp > existing.last_seen):
            existing.last_seen = timestamp
        if source and source not in existing.sources:
            existing.sources = sorted({*existing.sources, source})
        if file_path and file_path not in existing.sample_files and len(existing.sample_files) < 3:
            existing.sample_files.append(file_path)

    # 1 & 2. Merge Gate and Security Review rejection events across recent repo runs.
    runs = audit.list_runs(limit=max(1, max_runs), target_repo=target_repo)
    run_ids = [r.run_id for r in runs]
    events_by_run = audit.get_role_events_for_runs(run_ids)
    for run in runs:
        for ev in events_by_run.get(run.run_id, []):
            role_low = str(ev.get("role") or "").strip().lower()
            decision_low = str(ev.get("decision") or "").strip().lower()
            if decision_low not in _REJECT_DECISIONS:
                continue
            if role_low in _MERGE_ROLES:
                source = "merge_gate"
            elif role_low in _SECURITY_ROLES:
                source = "security_review"
            else:
                continue
            so = _load_structured_output(str(ev.get("transcript_path") or ""))
            created_at = str(ev.get("created_at") or run.finished_at or run.started_at or "")
            for msg, sugg, file_path, ts in _extract_event_observations(
                source=source,
                structured_output=so,
                created_at=created_at,
            ):
                _record_observation(
                    text=msg,
                    suggestion=sugg,
                    file_path=file_path,
                    timestamp=ts,
                    source=source,
                )

    # 3. Completed System Audit critical/high findings for target_repo.
    try:
        audits = audit.list_system_audits(target_repo=target_repo, limit=max(1, max_audits))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Skipping system_audits scan while harvesting lessons: %s", exc)
        audits = []
    for report in audits:
        if report.status != "completed":
            continue
        for finding in report.findings:
            if finding.severity not in {"critical", "high"}:
                continue
            combined_text = f"{finding.title}. {finding.description}".strip(". ")
            first_path = finding.evidence_paths[0] if finding.evidence_paths else ""
            _record_observation(
                text=combined_text,
                suggestion=finding.recommended_fix,
                file_path=first_path,
                timestamp=report.created_at or "",
                source="system_audit",
                audit_category=finding.category,
            )

    min_occ = max(1, int(min_occurrences))
    filtered = [les for les in buckets.values() if les.occurrences >= min_occ]
    ranked = _sort_lessons(filtered)[: max(1, int(max_lessons))]

    if persist and state_dir is not None:
        save_repo_lessons(
            state_dir,
            target_repo,
            ranked,
            completed_merge_gates_seen=count_completed_merge_gates(audit, target_repo),
            completed_system_audits_seen=count_completed_system_audits(audit, target_repo),
        )
    return ranked


def save_repo_lessons(
    state_dir: Path,
    target_repo: str,
    lessons: Sequence[StandingLesson],
    *,
    completed_merge_gates_seen: int = 0,
    completed_system_audits_seen: int = 0,
) -> Path:
    """Atomically write repo-scoped standing lessons to `<state_dir>/lessons/<repo_slug>.json`."""
    path = lessons_store_path(state_dir, target_repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    snapshot = RepoLessonsSnapshot(
        target_repo=target_repo,
        completed_merge_gates_seen=max(0, int(completed_merge_gates_seen)),
        completed_system_audits_seen=max(0, int(completed_system_audits_seen)),
        lessons=list(lessons),
    )
    tmp_path = path.with_suffix(f".json.tmp.{os.getpid()}")
    tmp_path.write_text(
        json.dumps(snapshot.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, path)
    return path


def load_persisted_lessons_snapshot(
    state_dir: Path,
    target_repo: str,
) -> RepoLessonsSnapshot | None:
    """Load `<state_dir>/lessons/<repo_slug>.json` if present and valid."""
    path = lessons_store_path(state_dir, target_repo)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return RepoLessonsSnapshot.model_validate(raw)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Ignoring unreadable lessons store at %s: %s", path, exc)
        return None


def load_persisted_lessons(state_dir: Path, target_repo: str) -> list[StandingLesson]:
    """Load harvested `StandingLesson` entries from `<state_dir>/lessons/<repo_slug>.json`."""
    snap = load_persisted_lessons_snapshot(state_dir, target_repo)
    return list(snap.lessons) if snap is not None else []


def load_checked_in_lessons(repo_path: Path | None) -> list[StandingLesson]:
    """Parse optional checked-in `<repo_path>/.vibefab/lessons.md` into pinned `StandingLesson` items."""
    if repo_path is None:
        return []
    lessons_md = repo_path / ".vibefab" / "lessons.md"
    if not lessons_md.is_file():
        return []
    try:
        text = lessons_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    lessons: list[StandingLesson] = []
    seen_keys: set[tuple[str, str]] = set()
    active_heading_cat = ""
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("<!--"):
            continue
        if stripped.startswith("#"):
            heading_text = stripped.lstrip("#").strip()
            active_heading_cat = _fallback_category(heading_text)
            if active_heading_cat == "general":
                active_heading_cat = ""
            continue
        match = _BULLET_PREFIX_RE.match(stripped)
        if not match:
            continue
        body = stripped[match.end() :].strip()
        if not body:
            continue
        explicit_cat = ""
        cat_match = _CATEGORY_TAG_RE.match(body)
        if cat_match:
            explicit_cat = cat_match.group(1).strip().lower().replace("-", "_")
            body = body[cat_match.end() :].strip()
        if not body:
            continue
        inferred_cat, pattern_key, _ = classify_finding(body)
        category = explicit_cat or active_heading_cat or inferred_cat or "general"
        rule = _clean_text(body, max_len=200)
        key = (category, pattern_key or hashlib.sha256(rule.lower().encode()).hexdigest()[:10])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        lessons.append(
            StandingLesson(
                id=_make_lesson_id(key[0], key[1]),
                category=key[0],
                pattern_key=key[1],
                rule=rule,
                occurrences=1,
                last_seen="",
                sources=["repo_lessons_md"],
                pinned=True,
            )
        )
    return lessons


def load_repo_standing_lessons(
    state_dir: Path,
    target_repo: str,
    *,
    repo_path: Path | None = None,
    max_items: int = DEFAULT_MAX_LESSON_ITEMS,
) -> list[StandingLesson]:
    """Merge checked-in `.vibefab/lessons.md` + persisted harvested lessons without duplicates."""
    checked_in = load_checked_in_lessons(repo_path)
    persisted = load_persisted_lessons(state_dir, target_repo)

    merged: dict[tuple[str, str], StandingLesson] = {}
    seen_rules: set[str] = set()

    for les in checked_in:
        key = (les.category, les.pattern_key)
        norm_rule = _WHITESPACE_RE.sub(" ", les.rule).strip().lower()
        merged[key] = les.model_copy(deep=True)
        seen_rules.add(norm_rule)

    for les in persisted:
        key = (les.category, les.pattern_key)
        norm_rule = _WHITESPACE_RE.sub(" ", les.rule).strip().lower()
        if key in merged:
            target = merged[key]
            target.occurrences = max(target.occurrences, les.occurrences)
            if les.last_seen and (not target.last_seen or les.last_seen > target.last_seen):
                target.last_seen = les.last_seen
            target.sources = sorted({*target.sources, *les.sources})
            continue
        if norm_rule in seen_rules:
            continue
        merged[key] = les.model_copy(deep=True)
        seen_rules.add(norm_rule)

    ranked = _sort_lessons(list(merged.values()))
    return ranked[: max(1, int(max_items))]


def _format_single_lesson_line(item: StandingLesson | dict[str, Any] | str) -> str:
    if isinstance(item, str):
        cleaned = _clean_text(item, max_len=200)
        return f"- {cleaned}" if cleaned else ""
    if isinstance(item, dict):
        cat = str(item.get("category") or "general").strip()
        rule = _clean_text(str(item.get("rule") or item.get("rule_text") or "").strip(), max_len=200)
        occ = int(item.get("occurrences") or 1)
        pinned = bool(item.get("pinned", False))
    else:
        cat = (item.category or "general").strip()
        rule = _clean_text(item.rule, max_len=200)
        occ = int(item.occurrences or 1)
        pinned = bool(item.pinned)
    if not rule:
        return ""
    occ_tag = f" ({occ}x)" if (occ > 1 and not pinned) else ""
    return f"- [{cat}]{occ_tag} {rule}"


def format_lessons_for_prompt(
    lessons: Sequence[StandingLesson | dict[str, Any] | str],
    *,
    max_items: int = DEFAULT_MAX_LESSON_ITEMS,
    max_chars: int = DEFAULT_MAX_LESSON_CHARS,
) -> str:
    """Format standing lessons into a crisp, strictly bounded bullet list for KV-cache-friendly prompts."""
    if not lessons or max_items <= 0 or max_chars <= 0:
        return ""

    lines: list[str] = []
    used_chars = 0
    for item in lessons:
        if len(lines) >= max_items:
            break
        line = _format_single_lesson_line(item)
        if not line:
            continue
        sep_len = 1 if lines else 0
        remaining = max_chars - used_chars - sep_len
        if remaining <= 0:
            break
        if len(line) <= remaining:
            lines.append(line)
            used_chars += sep_len + len(line)
        elif not lines:
            # Ensure even a single very long item respects max_chars cleanly.
            clipped = line[: max(1, remaining - 1)].rstrip(" ,;:-") + "…" if remaining > 1 else line[:remaining]
            lines.append(clipped)
            break
        else:
            break
    return "\n".join(lines)


def render_standing_lessons_section(
    lessons: Sequence[StandingLesson | dict[str, Any] | str],
    *,
    max_items: int = DEFAULT_MAX_LESSON_ITEMS,
    max_chars: int = DEFAULT_MAX_LESSON_CHARS,
) -> str:
    """Render the full `## Standing Repo Lessons (...)` markdown section, or empty string if none."""
    body = format_lessons_for_prompt(lessons, max_items=max_items, max_chars=max_chars)
    if not body:
        return ""
    return f"{STANDING_LESSONS_HEADING}\n{body}\n\n"


def maybe_refresh_repo_lessons(
    audit: AuditStore,
    config: FactoryConfig,
    *,
    target_repo: str | None = None,
    force: bool = False,
) -> list[StandingLesson] | None:
    """Periodically refresh persisted lessons after every N completed Merge Gates or System Audits.

    Runs deterministically (0 LLM tokens). Returns the updated lessons list if refreshed, else None.
    """
    lessons_cfg = getattr(config, "lessons", None)
    if lessons_cfg is None:
        return None
    if not lessons_cfg.enabled and not force:
        return None

    repo = (target_repo or config.target_repo or "").strip()
    if not repo:
        return None

    current_merges = count_completed_merge_gates(audit, repo)
    current_audits = count_completed_system_audits(audit, repo)

    should_refresh = force
    if not should_refresh:
        snapshot = load_persisted_lessons_snapshot(config.state_dir, repo)
        if snapshot is None:
            should_refresh = (current_merges > 0) or (current_audits > 0)
        else:
            merge_delta = current_merges - snapshot.completed_merge_gates_seen
            audit_delta = current_audits - snapshot.completed_system_audits_seen
            if (
                lessons_cfg.refresh_every_n_merge_gates > 0
                and merge_delta >= lessons_cfg.refresh_every_n_merge_gates
            ) or (
                lessons_cfg.refresh_every_n_system_audits > 0
                and audit_delta >= lessons_cfg.refresh_every_n_system_audits
            ):
                should_refresh = True

    if not should_refresh:
        return None

    lessons = harvest_recurring_lessons(
        audit,
        repo,
        state_dir=config.state_dir,
        max_runs=lessons_cfg.max_runs_to_scan,
        max_audits=lessons_cfg.max_audits_to_scan,
        max_lessons=max(lessons_cfg.max_items, 30),
        persist=True,
    )
    logger.info(
        "Refreshed standing repo lessons for %s (%d pattern(s); merges=%d, audits=%d)",
        repo,
        len(lessons),
        current_merges,
        current_audits,
    )
    return lessons
