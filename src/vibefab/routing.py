"""Deterministic specialist reviewer routing based on touched paths and risk surfaces."""

from __future__ import annotations

import fnmatch
import re
from pathlib import PurePosixPath

from vibefab.models import ReviewRoutingPlan, RoleName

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


DEFAULT_ADVERSARIAL_RISK_SURFACES: tuple[str, ...] = (
    "crypto",
    "auth",
    "keystore",
    "protocol",
    "session",
    "concurrency",
)


def find_matching_paths(
    changed_files: list[str],
    patterns: list[str],
) -> list[str]:
    """Return sorted list of changed files matching any configured glob pattern."""
    hits: set[str] = set()
    for rel_path in changed_files:
        norm = _normalize_rel_path(rel_path)
        if any(_matches_glob(norm, pat) for pat in patterns):
            hits.add(norm)
    return sorted(hits)


def find_protected_paths_hit(
    changed_files: list[str],
    protected_paths: list[str],
) -> list[str]:
    """Return sorted list of changed files matching any configured protected_paths pattern."""
    return find_matching_paths(changed_files, protected_paths)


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
    *,
    adversarial_security_paths: list[str] | None = None,
    trigger_on_protected_paths: bool = True,
    adversarial_risk_surfaces: list[str] | None = None,
) -> ReviewRoutingPlan:
    """Deterministically pick which specialist reviewers (and Frontier adversarial security) must run."""
    normalized_files = sorted({_normalize_rel_path(f) for f in changed_files if f.strip()})
    risk_flags = {flag.strip().lower() for flag in (architect_risk_surfaces or []) if flag.strip()}

    protected_hits = find_protected_paths_hit(normalized_files, protected_paths)
    adv_path_hits = (
        find_matching_paths(normalized_files, adversarial_security_paths)
        if adversarial_security_paths
        else []
    )
    adv_surface_triggers = {
        s.strip().lower()
        for s in (
            adversarial_risk_surfaces
            if adversarial_risk_surfaces is not None
            else DEFAULT_ADVERSARIAL_RISK_SURFACES
        )
        if s.strip()
    }
    matched_adv_surfaces = sorted(risk_flags & adv_surface_triggers)

    adversarial_reasons: list[str] = []
    adversarial_paths_combined: set[str] = set()
    if adv_path_hits:
        adversarial_paths_combined.update(adv_path_hits)
        adversarial_reasons.append(
            f"adversarial security paths touched ({', '.join(adv_path_hits[:6])})"
        )
    if trigger_on_protected_paths and protected_hits:
        adversarial_paths_combined.update(protected_hits)
        adversarial_reasons.append(
            f"protected paths touched ({', '.join(protected_hits[:6])})"
        )
    if matched_adv_surfaces:
        adversarial_reasons.append(
            f"high-risk surfaces flagged by Plan ({', '.join(matched_adv_surfaces)})"
        )
    adversarial_required = bool(adversarial_reasons)
    adversarial_paths_hit = sorted(adversarial_paths_combined)

    security_files = [f for f in normalized_files if _is_security_sensitive_file(f)]
    ui_files = [f for f in normalized_files if _is_ui_file(f)]

    reviewers: list[RoleName] = [RoleName.CODE_REVIEW]
    reasons: dict[str, str] = {
        RoleName.CODE_REVIEW.value: "Always required for code correctness, design, and test quality.",
    }

    if (
        protected_hits
        or security_files
        or "security" in risk_flags
        or adversarial_required
    ):
        reviewers.append(RoleName.SECURITY_REVIEW)
        why_parts: list[str] = []
        if protected_hits:
            why_parts.append(f"protected paths touched ({', '.join(protected_hits)})")
        if adv_path_hits:
            why_parts.append(
                f"adversarial security paths touched ({', '.join(adv_path_hits[:4])})"
            )
        if security_files:
            why_parts.append(f"security-sensitive files ({', '.join(security_files[:4])})")
        if "security" in risk_flags:
            why_parts.append("flagged by Plan risk_surfaces")
        if matched_adv_surfaces:
            why_parts.append(
                f"high-risk Plan surfaces ({', '.join(matched_adv_surfaces)})"
            )
        reasons[RoleName.SECURITY_REVIEW.value] = "; ".join(why_parts)

    if adversarial_required:
        reasons[RoleName.ADVERSARIAL_SECURITY.value] = "; ".join(adversarial_reasons)

    if ui_files or "ui" in risk_flags:
        reviewers.append(RoleName.UX_UI_REVIEW)
        why_parts = []
        if ui_files:
            why_parts.append(f"UI files touched ({', '.join(ui_files[:4])})")
        if "ui" in risk_flags:
            why_parts.append("flagged by Plan risk_surfaces")
        reasons[RoleName.UX_UI_REVIEW.value] = "; ".join(why_parts)

    return ReviewRoutingPlan(
        reviewers=reviewers,
        touched_files=normalized_files,
        protected_paths_hit=protected_hits,
        reasons=reasons,
        adversarial_security_required=adversarial_required,
        adversarial_security_paths_hit=adversarial_paths_hit,
        adversarial_security_reasons=adversarial_reasons,
    )
