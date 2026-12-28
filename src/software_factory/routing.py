"""Deterministic specialist reviewer routing based on touched paths and risk surfaces."""

from __future__ import annotations

import fnmatch
import re
from pathlib import PurePosixPath

from software_factory.models import ReviewRoutingPlan, RoleName

_UI_EXTENSIONS = {".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss", ".sass", ".less", ".html"}
_UI_PATH_SEGMENTS = {"components", "pages", "views", "ui", "frontend", "styles", "templates"}

_SECURITY_KEYWORDS_RE = re.compile(
    r"(^|[/_.-])(auth|oauth|jwt|token|secret|crypt|security|rbac|acl|permission|"
    r"billing|payment|stripe|webhook|migration|sql|sanitize|csrf|cors|session)([/_.-]|$)",
    re.IGNORECASE,
)


def _normalize_rel_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _matches_glob(rel_path: str, pattern: str) -> bool:
    """Match a POSIX relative path against a glob supporting `**/` prefixes and segments."""
    norm_path = _normalize_rel_path(rel_path)
    norm_pattern = _normalize_rel_path(pattern)
    if not norm_pattern:
        return False

    if fnmatch.fnmatch(norm_path, norm_pattern):
        return True

    # Support `**/foo/**` matching `foo/bar.py` at root as well as nested `a/foo/bar.py`.
    if norm_pattern.startswith("**/"):
        without_prefix = norm_pattern[3:]
        if fnmatch.fnmatch(norm_path, without_prefix):
            return True
        if without_prefix.endswith("/**") and norm_path.startswith(without_prefix[:-2]):
            return True

    if norm_pattern.endswith("/**"):
        prefix = norm_pattern[:-2]
        if norm_path.startswith(prefix):
            return True

    # Check segment-based match via PurePosixPath.
    try:
        if PurePosixPath(norm_path).match(norm_pattern):
            return True
    except ValueError:
        pass

    return False


def find_protected_paths_hit(
    changed_files: list[str],
    protected_paths: list[str],
) -> list[str]:
    """Return sorted list of changed files matching any configured protected_paths pattern."""
    hits: set[str] = set()
    for rel_path in changed_files:
        norm = _normalize_rel_path(rel_path)
        if any(_matches_glob(norm, pat) for pat in protected_paths):
            hits.add(norm)
    return sorted(hits)


def _is_ui_file(rel_path: str) -> bool:
    norm = _normalize_rel_path(rel_path)
    p = PurePosixPath(norm)
    if p.suffix.lower() in _UI_EXTENSIONS:
        return True
    lower_parts = {part.lower() for part in p.parts[:-1]}
    return bool(lower_parts & _UI_PATH_SEGMENTS)


def _is_security_sensitive_file(rel_path: str) -> bool:
    norm = _normalize_rel_path(rel_path)
    return bool(_SECURITY_KEYWORDS_RE.search(norm))


def plan_specialist_reviews(
    changed_files: list[str],
    protected_paths: list[str],
    architect_risk_surfaces: list[str] | None = None,
) -> ReviewRoutingPlan:
    """Deterministically pick which specialist reviewers must run for the current diff."""
    normalized_files = sorted({_normalize_rel_path(f) for f in changed_files if f.strip()})
    risk_flags = {flag.strip().lower() for flag in (architect_risk_surfaces or [])}

    protected_hits = find_protected_paths_hit(normalized_files, protected_paths)
    security_files = [f for f in normalized_files if _is_security_sensitive_file(f)]
    ui_files = [f for f in normalized_files if _is_ui_file(f)]

    reviewers: list[RoleName] = [RoleName.CODE_REVIEWER]
    reasons: dict[str, str] = {
        RoleName.CODE_REVIEWER.value: "Always required for code correctness, design, and test quality.",
    }

    if protected_hits or security_files or "security" in risk_flags:
        reviewers.append(RoleName.SECURITY_REVIEWER)
        why_parts: list[str] = []
        if protected_hits:
            why_parts.append(f"protected paths touched ({', '.join(protected_hits)})")
        if security_files:
            why_parts.append(f"security-sensitive files ({', '.join(security_files[:4])})")
        if "security" in risk_flags:
            why_parts.append("flagged by Architect risk_surfaces")
        reasons[RoleName.SECURITY_REVIEWER.value] = "; ".join(why_parts)

    if ui_files or "ui" in risk_flags:
        reviewers.append(RoleName.UX_UI_REVIEWER)
        why_parts = []
        if ui_files:
            why_parts.append(f"UI files touched ({', '.join(ui_files[:4])})")
        if "ui" in risk_flags:
            why_parts.append("flagged by Architect risk_surfaces")
        reasons[RoleName.UX_UI_REVIEWER.value] = "; ".join(why_parts)

    return ReviewRoutingPlan(
        reviewers=reviewers,
        touched_files=normalized_files,
        protected_paths_hit=protected_hits,
        reasons=reasons,
    )
