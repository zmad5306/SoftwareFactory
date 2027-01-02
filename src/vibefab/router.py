"""Autonomous Local-First Complexity & Risk Router (0-token deterministic evaluators)."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from vibefab.config import (
    DEFAULT_UAT_PROVIDER,
    FactoryConfig,
    FrontierTierName,
    RouterConfig,
    TargetRepoConfig,
    resolve_frontier_tier,
)
from vibefab.issue_parser import parse_issue_metadata
from vibefab.models import (
    ArchitectOutput,
    CommandEvidence,
    FrontierTier,
    GitHubIssue,
    IntegrityCheckReport,
    MergeConflictInfo,
    ParsedIssueMetadata,
    PlanRoute,
    PlanRouteDecision,
    PreBuildRoute,
    PreBuildRouteDecision,
    PreMergeRoute,
    PreMergeRouteDecision,
    ProductOwnerOutput,
    RiskLevel,
    RunRouterDecisions,
)
from vibefab.routing import (
    DEFAULT_ADVERSARIAL_RISK_SURFACES,
    _normalize_rel_path,
    find_matching_paths,
    find_protected_paths_hit,
)

if TYPE_CHECKING:
    from vibefab.github_client import GitHubControlPlane

__all__ = [
    "PlanRouteDecision",
    "PreBuildRouteDecision",
    "PreMergeRouteDecision",
    "RunRouterDecisions",
    "cap_frontier_tier",
    "compute_split_depth",
    "count_diff_loc",
    "escalate_frontier_tier",
    "evaluate_plan_route",
    "evaluate_pre_build_route",
    "evaluate_pre_merge_route",
    "extract_path_hints",
    "extract_subsystems",
    "is_heavy_merge_conflict",
    "is_sql_migration_path",
    "parse_estimated_loc_hint",
    "should_suppress_standalone_adversarial_security",
]

_MONOREPO_CONTAINER_DIRS: frozenset[str] = frozenset(
    {
        "crates",
        "packages",
        "apps",
        "services",
        "libs",
        "modules",
        "plugins",
        "cmd",
        "internal",
    }
)
_AUXILIARY_TOP_DIRS: frozenset[str] = frozenset(
    {"tests", "test", "__tests__", "spec", "docs", "doc", "scripts", ".github"}
)
_TIER_ORDER: tuple[FrontierTierName, ...] = ("fast", "standard", "deep")
_CRYPTO_AUTH_SURFACES: frozenset[str] = frozenset(
    {"crypto", "auth", "keystore", "protocol", "session", "security"}
)
_PLAN_HIGH_RISK_LABELS: frozenset[str] = frozenset(
    {
        "tier:frontier",
        "plan:frontier",
        "risk:high",
        "security",
        "crypto",
        "auth",
        "area:crypto",
        "area:auth",
        "area:security",
        "area:keystore",
        "area:sandbox",
        "area:protocol",
    }
)
_PLAN_MEDIUM_RISK_LABELS: frozenset[str] = frozenset(
    {
        "risk:medium",
        "migrations",
        "area:migrations",
        "area:storage",
        "area:server",
        "area:concurrency",
    }
)
_PLAN_HIGH_RISK_KEYWORDS_RE = re.compile(
    r"\b(?:crypto(?:graph\w*)?|aead|hkdf|argon2|ed25519|x25519|ml-?kem|keystore|zeroiz\w*|"
    r"verify_strict|wire\s+protocol|handshake|oauth|jwt|totp|webauthn|session\s+token|"
    r"auth(?:entication|orization)?|rbac|acl|sandbox\s+isolat\w*|unsafe\s+ffi|lok-?worker)\b",
    re.IGNORECASE,
)
_PLAN_MEDIUM_RISK_KEYWORDS_RE = re.compile(
    r"\b(?:sql\s+migration|schema\s+migration|for\s+update|lock\s+order\w*|"
    r"deadlock|toctou|concurrency|cross-?crate|multi-?crate)\b",
    re.IGNORECASE,
)
_PATH_HINT_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])"
    r"((?:\.?[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.(?:rs|py|ts|tsx|js|jsx|go|sql|toml|yml|yaml|json|sh|c|h|cpp|hpp))"
    r"(?![A-Za-z0-9_.-])"
)
_LOC_RANGE_RE = re.compile(
    r"(?:estimated[_\s-]?loc|estimated[_\s-]?scope|loc|lines(?:\s+of\s+code)?)"
    r"\s*[:=~≈]?\s*~?\s*(\d{1,3}(?:,\d{3})+|\d{2,6})(?:\s*[-–—to]+\s*~?\s*(\d{1,3}(?:,\d{3})+|\d{2,6}))?",
    re.IGNORECASE,
)
_INLINE_LOC_RE = re.compile(
    r"~?\s*(\d{1,3}(?:,\d{3})+|\d{2,6})(?:\s*[-–—]\s*~?\s*(\d{1,3}(?:,\d{3})+|\d{2,6}))?\s*(?:loc|lines\s+of\s+code)\b",
    re.IGNORECASE,
)
_SPLIT_FROM_RE = re.compile(r"(?:split[_\s-]?from|parent)\s*:\s*#?(\d+)", re.IGNORECASE)
_SPLIT_FROM_QUOTE_RE = re.compile(r">\s*Split\s+from\s+#(\d+)", re.IGNORECASE)
_SQL_MIGRATION_FILE_RE = re.compile(r"(?:^|/)(?:\d{3,4}_.*\.sql|.*migration.*\.sql)$", re.IGNORECASE)


def escalate_frontier_tier(tier: FrontierTierName, steps: int = 1) -> FrontierTierName:
    """Escalate a Frontier tier upward (`fast` -> `standard` -> `deep`), clamping at `deep`."""
    idx = _TIER_ORDER.index(tier)
    next_idx = min(len(_TIER_ORDER) - 1, max(0, idx + max(0, steps)))
    return _TIER_ORDER[next_idx]


def cap_frontier_tier(tier: FrontierTierName, ceiling: FrontierTierName) -> FrontierTierName:
    """Clamp a Frontier tier downward so it does not exceed `ceiling`."""
    return _TIER_ORDER[min(_TIER_ORDER.index(tier), _TIER_ORDER.index(ceiling))]


def _is_child_or_followup_issue(issue: GitHubIssue, metadata: ParsedIssueMetadata) -> bool:
    """Return True if `issue` is a child sub-issue or parent-acceptance follow-up under a parent story."""
    raw_followup = metadata.extra.get("parent_acceptance_followup")
    if isinstance(raw_followup, bool) and raw_followup:
        return True
    if isinstance(raw_followup, str) and raw_followup.strip().lower() in {"true", "yes", "1"}:
        return True
    if _extract_split_parent_number(issue, metadata) is not None:
        return True
    return compute_split_depth(issue, metadata) >= 1


def is_sql_migration_path(path: str) -> bool:
    """Return True if a relative path looks like a SQL schema migration file."""
    norm = _normalize_rel_path(path)
    low = norm.lower()
    if not low:
        return False
    if "/migrations/" in f"/{low}" or low.startswith("migrations/"):
        return True
    return bool(_SQL_MIGRATION_FILE_RE.search(low))


def extract_subsystems(paths: list[str]) -> list[str]:
    """Identify distinct top-level subsystems/crates touched by a list of relative file paths.

    Auxiliary directories (`tests/`, `docs/`, `scripts/`) are excluded when production code files
    are also present so a single-subsystem story with unit tests counts as 1 subsystem.
    """
    primary: set[str] = set()
    auxiliary: set[str] = set()

    for raw in paths:
        norm = _normalize_rel_path(raw)
        if not norm:
            continue
        parts = PurePosixPath(norm).parts
        if not parts:
            continue
        top = parts[0].lower()
        if top in _AUXILIARY_TOP_DIRS:
            auxiliary.add(parts[0])
            continue
        if top in _MONOREPO_CONTAINER_DIRS and len(parts) >= 2 or top == "src" and len(parts) >= 3:
            primary.add(f"{parts[0]}/{parts[1]}")
        elif len(parts) >= 2:
            primary.add(parts[0])
        else:
            primary.add("root")

    if primary:
        return sorted(primary)
    return sorted(auxiliary)


def _parse_int_loc(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    if isinstance(value, str):
        nums = [
            int(m.replace(",", ""))
            for m in re.findall(r"\d{1,3}(?:,\d{3})+|\d{2,6}", value)
        ]
        if nums:
            return max(nums)
    return 0


def parse_estimated_loc_hint(body: str, extra_meta: dict[str, Any] | None = None) -> int:
    """Extract an upper-bound estimated LOC hint from issue metadata or body text (0 if absent)."""
    best = 0
    if isinstance(extra_meta, dict):
        for key in ("estimated_loc", "loc", "estimated_scope", "scope_loc"):
            if key in extra_meta:
                best = max(best, _parse_int_loc(extra_meta[key]))

    text = body or ""
    for pattern in (_LOC_RANGE_RE, _INLINE_LOC_RE):
        for match in pattern.finditer(text):
            low = int(match.group(1).replace(",", ""))
            high = int(match.group(2).replace(",", "")) if match.group(2) else low
            best = max(best, low, high)
    return best


def _extract_split_parent_number(issue: GitHubIssue, metadata: ParsedIssueMetadata) -> int | None:
    raw = metadata.extra.get("split_from")
    if isinstance(raw, int) and raw > 0 and raw != issue.number:
        return raw
    if isinstance(raw, str):
        m = re.search(r"(\d+)", raw)
        if m:
            num = int(m.group(1))
            if num > 0 and num != issue.number:
                return num

    body = issue.body or ""
    for pattern in (_SPLIT_FROM_QUOTE_RE, _SPLIT_FROM_RE):
        m = pattern.search(body)
        if m:
            num = int(m.group(1))
            if num > 0 and num != issue.number:
                return num
    return None


def compute_split_depth(
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    *,
    github: GitHubControlPlane | None = None,
    all_issues: list[GitHubIssue] | None = None,
    max_walk: int = 10,
) -> int:
    """Compute auto-split lineage depth from `split_depth` metadata or `split_from` ancestry."""
    raw_depth = metadata.extra.get("split_depth")
    if isinstance(raw_depth, int) and not isinstance(raw_depth, bool) and raw_depth >= 0:
        return raw_depth
    if isinstance(raw_depth, str) and raw_depth.strip().isdigit():
        return int(raw_depth.strip())

    issue_map: dict[int, GitHubIssue] = {
        iss.number: iss for iss in (all_issues or [])
    }
    depth = 0
    seen: set[int] = {issue.number}
    cur_issue = issue
    cur_meta = metadata

    while depth < max_walk:
        parent_num = _extract_split_parent_number(cur_issue, cur_meta)
        if parent_num is None or parent_num in seen:
            break
        depth += 1
        seen.add(parent_num)

        parent_issue = issue_map.get(parent_num)
        if parent_issue is None and github is not None:
            try:
                parent_issue = github.get_issue(parent_num)
            except Exception:  # noqa: BLE001
                parent_issue = None
        if parent_issue is None:
            break
        parent_meta = parse_issue_metadata(parent_issue)
        parent_explicit = parent_meta.extra.get("split_depth")
        if (
            isinstance(parent_explicit, int)
            and not isinstance(parent_explicit, bool)
            and parent_explicit >= 0
        ):
            return depth + parent_explicit
        cur_issue = parent_issue
        cur_meta = parent_meta

    return depth


def count_diff_loc(diff_text: str) -> tuple[int, int]:
    """Count `(additions, deletions)` across all hunks of a unified git diff."""
    additions = 0
    deletions = 0
    in_hunk = False
    for line in (diff_text or "").splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            continue
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if line.startswith("+") and not line.startswith("+++ "):
            additions += 1
        elif line.startswith("-") and not line.startswith("--- "):
            deletions += 1
    return additions, deletions


def should_suppress_standalone_adversarial_security(
    config: FactoryConfig,
    *,
    inline_merge_enabled: bool,
) -> bool:
    """Return True when standalone pre-Accept Frontier Adversarial Security should be consolidated into Merge."""
    return bool(
        config.router.enabled
        and config.router.consolidate_adversarial_and_merge
        and inline_merge_enabled
    )


def extract_path_hints(text: str) -> list[str]:
    """Extract normalized repo-relative file path hints mentioned in an issue body or Spec output."""
    if not text:
        return []
    hits: set[str] = set()
    for match in _PATH_HINT_RE.finditer(text):
        raw = match.group(1)
        start_idx = match.start()
        prefix_window = text[max(0, start_idx - 10) : start_idx].lower()
        if "://" in prefix_window:
            continue
        norm = _normalize_rel_path(raw)
        if not norm or ".." in PurePosixPath(norm).parts:
            continue
        hits.add(norm)
    return sorted(hits)


def is_heavy_merge_conflict(
    conflict_info: MergeConflictInfo | None,
    router_cfg: RouterConfig,
) -> bool:
    """Return True when unresolved merge conflicts exceed local Tier-1 thresholds."""
    if conflict_info is None or not conflict_info.has_conflicts:
        return False
    return (
        conflict_info.file_count > router_cfg.conflict_local_max_files
        or conflict_info.total_hunks > router_cfg.conflict_local_max_hunks
    )


def evaluate_plan_route(
    *,
    config: FactoryConfig,
    target_config: TargetRepoConfig,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    po_output: ProductOwnerOutput | None = None,
    is_rework: bool = False,
    prior_failed_local_runs: int = 0,
    prior_local_cap_exhausted: bool = False,
    prior_merge_rejections: int = 0,
    provider_override: str | None = None,
    conflict_info: MergeConflictInfo | None = None,
) -> PlanRouteDecision:
    """Deterministic 0-token Pre-Plan (Planner vs. Worker) evaluator called right after Spec."""
    router_cfg = config.router
    if not router_cfg.enabled or not router_cfg.frontier_plan_enabled:
        reason = (
            "Smart routing is disabled; using the local model to plan"
            if not router_cfg.enabled
            else "Frontier planning is disabled; using the local model to plan"
        )
        return PlanRouteDecision(
            route="local_plan",
            risk_level="low",
            frontier_tier="none",
            reasons=[reason],
            prior_failed_local_runs=prior_failed_local_runs,
            is_rework=is_rework,
        )

    corpus_parts = [issue.title or "", issue.body or ""]
    if po_output is not None:
        if po_output.summary:
            corpus_parts.append(po_output.summary)
        corpus_parts.extend(po_output.acceptance_criteria)
    corpus = "\n".join(corpus_parts)

    path_hints = extract_path_hints(corpus)
    adv_paths_hit = find_matching_paths(path_hints, target_config.adversarial_security_paths)
    protected_paths_hit = find_protected_paths_hit(path_hints, target_config.protected_paths)
    sql_migrations_hit = [p for p in path_hints if is_sql_migration_path(p)]
    subsystems = extract_subsystems(path_hints)
    estimated_loc = parse_estimated_loc_hint(issue.body, metadata.extra)

    labels_lower = {lbl.strip().lower() for lbl in issue.labels if str(lbl).strip()}
    high_labels = sorted(labels_lower & _PLAN_HIGH_RISK_LABELS)
    medium_labels = sorted(labels_lower & _PLAN_MEDIUM_RISK_LABELS)

    high_keywords = sorted(
        {m.group(0).strip().lower() for m in _PLAN_HIGH_RISK_KEYWORDS_RE.finditer(corpus)}
    )
    medium_keywords = sorted(
        {m.group(0).strip().lower() for m in _PLAN_MEDIUM_RISK_KEYWORDS_RE.finditer(corpus)}
    )

    explicit_frontier = (
        issue.has_label("tier:frontier")
        or issue.has_label("plan:frontier")
        or str(metadata.extra.get("tier") or "").strip().lower() == "frontier"
    )

    matched_paths = sorted(set(adv_paths_hit) | set(protected_paths_hit) | set(sql_migrations_hit))
    matched_signals: list[str] = []
    if high_labels:
        matched_signals.extend(f"label:{lbl}" for lbl in high_labels[:4])
    if high_keywords:
        matched_signals.extend(f"keyword:{kw}" for kw in high_keywords[:4])
    if medium_labels:
        matched_signals.extend(f"label:{lbl}" for lbl in medium_labels[:4])
    if medium_keywords:
        matched_signals.extend(f"keyword:{kw}" for kw in medium_keywords[:4])

    risk_reasons: list[str] = []
    if adv_paths_hit:
        risk_reasons.append(
            f"Touches security-sensitive files: {', '.join(adv_paths_hit[:5])}"
        )
    if high_labels:
        risk_reasons.append(f"Marked high-risk ({', '.join(high_labels[:4])})")
    if high_keywords:
        risk_reasons.append(
            f"Involves sensitive domain areas: {', '.join(high_keywords[:5])}"
        )

    medium_reasons: list[str] = []
    if protected_paths_hit:
        medium_reasons.append(
            f"Touches protected files: {', '.join(protected_paths_hit[:5])}"
        )
    if sql_migrations_hit:
        medium_reasons.append(
            f"Includes database migration files: {', '.join(sql_migrations_hit[:4])}"
        )
    if medium_labels:
        medium_reasons.append(f"Marked medium-risk ({', '.join(medium_labels[:4])})")
    if medium_keywords:
        medium_reasons.append(
            f"Involves moderate-risk areas: {', '.join(medium_keywords[:5])}"
        )
    if len(subsystems) > router_cfg.local_max_subsystems:
        medium_reasons.append(
            f"Spans {len(subsystems)} areas of the codebase ({', '.join(subsystems[:4])})"
        )
    if estimated_loc > router_cfg.local_max_estimated_loc:
        medium_reasons.append(
            f"Estimated size (~{estimated_loc} lines) exceeds the local-only limit "
            f"({router_cfg.local_max_estimated_loc} lines)"
        )

    if adv_paths_hit or high_labels or high_keywords:
        risk_level: RiskLevel = "high"
    elif medium_reasons:
        risk_level = "medium"
    else:
        risk_level = "low"

    allowed_risk_levels = {str(lvl).strip().lower() for lvl in router_cfg.frontier_plan_on_risk_levels}
    risk_triggered = risk_level in allowed_risk_levels
    prior_failure_triggered = bool(
        router_cfg.frontier_plan_on_prior_failure
        and (prior_failed_local_runs >= 1 or prior_local_cap_exhausted)
    )
    rework_triggered = bool(is_rework)
    large_loc_triggered = bool(
        router_cfg.frontier_plan_min_estimated_loc > 0
        and estimated_loc >= router_cfg.frontier_plan_min_estimated_loc
    )
    large_files_triggered = len(path_hints) >= router_cfg.local_max_files
    large_story_triggered = bool(large_loc_triggered or large_files_triggered)
    heavy_conflict_triggered = is_heavy_merge_conflict(conflict_info, router_cfg)

    # On targeted Merge-gate reworks, the Merge gate already supplied exact file:line findings and
    # rework instructions — skip redundant Frontier Plan unless explicitly requested, configured,
    # or unresolved heavy merge conflicts remain on the branch.
    if (
        is_rework
        and prior_merge_rejections >= 1
        and not router_cfg.frontier_plan_on_merge_rework
        and not explicit_frontier
        and not heavy_conflict_triggered
    ):
        return PlanRouteDecision(
            route="local_plan",
            risk_level=risk_level,
            frontier_tier="none",
            resolved_model="",
            resolved_effort="",
            reasons=[
                "Merge gate already provided specific rework findings — planning locally without re-running Frontier Plan"
            ],
            matched_paths=matched_paths,
            matched_risk_signals=matched_signals,
            prior_failed_local_runs=prior_failed_local_runs,
            is_rework=is_rework,
        )

    if (
        explicit_frontier
        or risk_triggered
        or rework_triggered
        or prior_failure_triggered
        or large_story_triggered
        or heavy_conflict_triggered
    ):
        reasons: list[str] = []
        if explicit_frontier:
            reasons.append("Issue explicitly requested Frontier planning")
        if heavy_conflict_triggered and conflict_info is not None:
            reasons.append(
                f"Unresolved heavy merge conflicts ({conflict_info.file_count} file(s), "
                f"{conflict_info.total_hunks} hunk(s)) exceed local limits "
                f"({router_cfg.conflict_local_max_files} files / {router_cfg.conflict_local_max_hunks} hunks)"
            )
        if risk_triggered:
            reasons.extend(risk_reasons if risk_level == "high" else medium_reasons)
            if not reasons:
                reasons.append(f"{risk_level.capitalize()}-risk issue routed to Frontier planning")
        if large_loc_triggered:
            reasons.append(
                f"Estimated size (~{estimated_loc} lines) is above the {router_cfg.frontier_plan_min_estimated_loc}-line threshold for Frontier planning"
            )
        if large_files_triggered:
            reasons.append(
                f"Touches ~{len(path_hints)} files (above the {router_cfg.local_max_files}-file local planning limit)"
            )
        if rework_triggered:
            reasons.append("Changes were requested on this issue, so Frontier is updating the plan")
        if prior_failure_triggered:
            run_word = "run" if prior_failed_local_runs == 1 else "runs"
            cap_note = " and hit the local retry cap" if prior_local_cap_exhausted else ""
            reasons.append(
                f"Local builds failed {prior_failed_local_runs} prior {run_word}{cap_note}, so Frontier is creating the plan"
            )

        base_tier: FrontierTierName = router_cfg.frontier_plan_tier
        if risk_level == "high" or adv_paths_hit:
            # High-risk / adversarial paths use at least `standard` (never auto-escalating to `deep` / neon high).
            chosen_tier: FrontierTierName = "standard" if base_tier == "fast" else base_tier
        else:
            chosen_tier = base_tier

        provider = (
            provider_override
            or router_cfg.frontier_plan_provider
            or config.refinement.provider
            or config.external_uat.provider
            or DEFAULT_UAT_PROVIDER
        )
        model, effort = resolve_frontier_tier(
            chosen_tier,
            provider,
            tiers=router_cfg.frontier_tiers,
        )
        reasons.append(
            "Frontier will create the implementation plan, then the local model will build the code"
        )
        route: PlanRoute = "frontier_plan"
        return PlanRouteDecision(
            route=route,
            risk_level=risk_level,
            frontier_tier=chosen_tier,
            resolved_model=model,
            resolved_effort=effort,
            reasons=reasons,
            matched_paths=matched_paths,
            matched_risk_signals=matched_signals,
            prior_failed_local_runs=prior_failed_local_runs,
            is_rework=is_rework,
        )

    local_reasons = [
        f"{risk_level.capitalize()}-risk task — planning locally without using Frontier"
    ]
    if medium_reasons:
        local_reasons.append(medium_reasons[0])
    return PlanRouteDecision(
        route="local_plan",
        risk_level=risk_level,
        frontier_tier="none",
        resolved_model="",
        resolved_effort="",
        reasons=local_reasons,
        matched_paths=matched_paths,
        matched_risk_signals=matched_signals,
        prior_failed_local_runs=prior_failed_local_runs,
        is_rework=is_rework,
    )


def evaluate_pre_build_route(
    *,
    config: FactoryConfig,
    target_config: TargetRepoConfig,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    architect_output: ArchitectOutput,
    is_rework: bool = False,
    split_depth: int = 0,
    prior_failed_local_runs: int = 0,
    prior_local_cap_exhausted: bool = False,
    prior_merge_rejections: int = 0,
    frontier_builds_today: int = 0,
) -> PreBuildRouteDecision:
    """Deterministic 0-token Pre-Build evaluator called right after Plan."""
    router_cfg = config.router
    build_steps = list(architect_output.build_steps or [])
    step_count = len(build_steps)
    raw_planned_files = list(architect_output.files_to_modify)
    if not raw_planned_files and build_steps:
        raw_planned_files = [
            f for bs in build_steps for f in bs.files_to_modify if str(f).strip()
        ]
    planned_files = sorted(
        {_normalize_rel_path(f) for f in raw_planned_files if str(f).strip()}
    )
    file_count = len(planned_files)
    subsystems = extract_subsystems(planned_files)
    subsystem_count = len(subsystems)
    estimated_loc = parse_estimated_loc_hint(issue.body, metadata.extra)
    step_loc_sum = sum(
        bs.estimated_loc for bs in build_steps if bs.estimated_loc is not None and bs.estimated_loc > 0
    )
    effective_loc = max(estimated_loc, step_loc_sum)

    if not router_cfg.enabled:
        return PreBuildRouteDecision(
            route="local_build",
            complexity_score=0,
            risk_level="low",
            frontier_tier="none",
            reasons=["Smart routing is disabled; building locally"],
            planned_files=file_count,
            subsystems=subsystems,
            estimated_loc=effective_loc,
            split_depth=split_depth,
            build_steps_count=step_count,
        )

    risk_surfaces = {s.strip().lower() for s in architect_output.risk_surfaces if s.strip()}
    adv_paths_hit = find_matching_paths(planned_files, target_config.adversarial_security_paths)
    protected_paths_hit = find_protected_paths_hit(planned_files, target_config.protected_paths)
    adv_surface_triggers = {
        s.strip().lower()
        for s in (
            config.adversarial_security.trigger_on_risk_surfaces
            or list(DEFAULT_ADVERSARIAL_RISK_SURFACES)
        )
        if s.strip()
    }
    matched_adv_surfaces = sorted(risk_surfaces & adv_surface_triggers)
    sql_migrations_hit = [f for f in planned_files if is_sql_migration_path(f)]
    is_crypto_or_auth = bool(adv_paths_hit) or bool(risk_surfaces & _CRYPTO_AUTH_SURFACES)

    if adv_paths_hit or matched_adv_surfaces:
        risk_level: RiskLevel = "high"
    elif (
        protected_paths_hit
        or sql_migrations_hit
        or subsystem_count > router_cfg.local_max_subsystems
    ):
        risk_level = "medium"
    else:
        risk_level = "low"

    # Compute deterministic 0-100 complexity score
    file_pts = min(40, int((file_count / max(1, router_cfg.local_max_files)) * 35))
    subsys_pts = min(25, max(0, subsystem_count - 1) * 12)
    loc_pts = (
        min(20, int((effective_loc / max(1, router_cfg.local_max_estimated_loc)) * 20))
        if effective_loc > 0
        else 0
    )
    risk_pts = 15 if risk_level == "high" else (8 if risk_level == "medium" else 0)
    history_pts = 10 if (prior_failed_local_runs > 0 or prior_local_cap_exhausted) else 0
    complexity_score = min(100, file_pts + subsys_pts + loc_pts + risk_pts + history_pts)

    has_tier_frontier_label = (
        issue.has_label("tier:frontier")
        or str(metadata.extra.get("tier") or "").strip().lower() == "frontier"
    )
    is_indivisible = (split_depth >= router_cfg.max_split_depth) or (0 < file_count <= 2)

    # Validate whether Plan decomposed a cohesive human story into local-sized BuildSteps.
    per_step_max_loc = 500
    invalid_step_reasons: list[str] = []
    if step_count >= 2:
        for idx, bs in enumerate(build_steps):
            sid = bs.step_id.strip() or f"step-{idx + 1}"
            step_files_norm = {
                _normalize_rel_path(f) for f in bs.files_to_modify if str(f).strip()
            }
            if len(step_files_norm) > router_cfg.local_max_files:
                invalid_step_reasons.append(
                    f"Build step '{sid}' touches {len(step_files_norm)} files "
                    f"(above the {router_cfg.local_max_files}-file per-step limit)"
                )
            if bs.estimated_loc is not None and bs.estimated_loc > per_step_max_loc:
                invalid_step_reasons.append(
                    f"Build step '{sid}' is ~{bs.estimated_loc} lines "
                    f"(above the {per_step_max_loc}-line per-step limit)"
                )

    epic_oversized_reasons: list[str] = []
    if not is_rework:
        if subsystem_count > router_cfg.max_single_pr_subsystems:
            epic_oversized_reasons.append(
                f"Spans {subsystem_count} areas ({', '.join(subsystems)}), above the "
                f"{router_cfg.max_single_pr_subsystems}-area single-PR limit"
            )
        if effective_loc > router_cfg.max_single_pr_loc:
            epic_oversized_reasons.append(
                f"Estimated size (~{effective_loc} lines) exceeds the "
                f"{router_cfg.max_single_pr_loc}-line single-PR limit"
            )
        if step_count > router_cfg.max_build_steps:
            epic_oversized_reasons.append(
                f"Plan requires {step_count} steps (above the {router_cfg.max_build_steps}-step limit)"
            )

    can_multi_step_build = bool(
        router_cfg.multi_step_build_enabled
        and 2 <= step_count <= router_cfg.max_build_steps
        and not epic_oversized_reasons
        and (
            not invalid_step_reasons
            or is_rework
            or split_depth >= router_cfg.max_split_depth
            or not router_cfg.auto_split_oversized
        )
    )

    oversized_reasons: list[str] = list(epic_oversized_reasons)
    if not is_rework and not can_multi_step_build:
        oversized_reasons.extend(invalid_step_reasons)
        planned_preview = ", ".join(planned_files[:15])
        if file_count > 15:
            planned_preview += f", ... (+{file_count - 15} more)"
        if file_count > router_cfg.local_max_files:
            oversized_reasons.append(
                f"Touches {file_count} files (above the {router_cfg.local_max_files}-file local build limit): "
                f"{planned_preview}"
            )
        if (
            config.rescope.plan_max_files > 0
            and file_count > config.rescope.plan_max_files
        ):
            oversized_reasons.append(
                f"Touches {file_count} files (above the {config.rescope.plan_max_files}-file breakdown threshold): "
                f"{planned_preview}"
            )
        if subsystem_count > router_cfg.local_max_subsystems and subsystem_count <= router_cfg.max_single_pr_subsystems:
            oversized_reasons.append(
                f"Spans {subsystem_count} areas ({', '.join(subsystems)}) without a multi-step build plan"
            )
        if effective_loc > router_cfg.local_max_estimated_loc and effective_loc <= router_cfg.max_single_pr_loc:
            oversized_reasons.append(
                f"Estimated size (~{effective_loc} lines) exceeds the {router_cfg.local_max_estimated_loc}-line single-pass local limit"
            )
        if prior_local_cap_exhausted and split_depth == 0:
            oversized_reasons.append(
                "A prior local build hit its token or retry limit before completing"
            )

    daily_cap = router_cfg.max_frontier_builds_per_day
    under_daily_cap = daily_cap == 0 or frontier_builds_today < daily_cap

    # 1. Explicit `tier:frontier` label -> direct Frontier build escape (bounded by daily cap)
    if has_tier_frontier_label:
        if router_cfg.allow_frontier_build_escape and under_daily_cap:
            escape_tier: FrontierTierName = "deep" if is_crypto_or_auth else "standard"
            provider = config.fallback.provider or DEFAULT_UAT_PROVIDER
            model, effort = resolve_frontier_tier(
                escape_tier,
                provider,
                tiers=router_cfg.frontier_tiers,
            )
            reasons = ["Issue explicitly requested Frontier build execution"]
            if is_crypto_or_auth:
                reasons.append("Touches security/crypto code, so using the deep Frontier tier")
            return PreBuildRouteDecision(
                route="frontier_build_escape",
                complexity_score=complexity_score,
                risk_level=risk_level,
                frontier_tier=escape_tier,
                resolved_model=model,
                resolved_effort=effort,
                reasons=reasons,
                planned_files=file_count,
                subsystems=subsystems,
                estimated_loc=effective_loc,
                split_depth=split_depth,
                build_steps_count=step_count,
            )
        if not under_daily_cap:
            return PreBuildRouteDecision(
                route="needs_human",
                complexity_score=complexity_score,
                risk_level=risk_level,
                frontier_tier="none",
                reasons=[
                    "Issue requested a Frontier build, but the daily Frontier build limit was reached "
                    f"({frontier_builds_today} of {daily_cap} used today)",
                ],
                planned_files=file_count,
                subsystems=subsystems,
                estimated_loc=effective_loc,
                split_depth=split_depth,
                build_steps_count=step_count,
            )

    # 2. Repeated Merge-gate rejections on local rework -> escalate to Frontier assist before hitting max_uat_rounds
    # (Evaluated before multi-step local build so 2x+ rejected PRs escalate rather than looping locally.)
    merge_esc_threshold = router_cfg.escalate_to_frontier_after_merge_rejections
    if (
        is_rework
        and merge_esc_threshold > 0
        and prior_merge_rejections >= merge_esc_threshold
        and router_cfg.allow_frontier_build_escape
        and under_daily_cap
    ):
        escape_tier = "deep" if is_crypto_or_auth else "standard"
        provider = config.fallback.provider or DEFAULT_UAT_PROVIDER
        model, effort = resolve_frontier_tier(
            escape_tier,
            provider,
            tiers=router_cfg.frontier_tiers,
        )
        round_word = "review" if prior_merge_rejections == 1 else "reviews"
        cap_str = f" ({frontier_builds_today + 1} of {daily_cap} daily limit)" if daily_cap else ""
        reasons = [
            f"Local rework already failed {prior_merge_rejections} Merge gate {round_word}; "
            f"handing this rework directly to Frontier assist{cap_str}",
        ]
        if is_crypto_or_auth:
            reasons.append("Touches security/crypto code, so using the deep Frontier tier")
        return PreBuildRouteDecision(
            route="frontier_build_escape",
            complexity_score=complexity_score,
            risk_level=risk_level,
            frontier_tier=escape_tier,
            resolved_model=model,
            resolved_effort=effort,
            reasons=reasons,
            planned_files=file_count,
            subsystems=subsystems,
            estimated_loc=effective_loc,
            split_depth=split_depth,
            build_steps_count=step_count,
        )

    # 3. Valid Multi-Step Local Build on ONE branch (works for cohesive stories AND large PR reworks)
    if can_multi_step_build:
        loc_note = f", ~{effective_loc} lines" if effective_loc > 0 else ""
        if is_rework:
            reasons = [
                f"Applying PR rework in {step_count} focused local steps on the PR branch "
                f"({file_count} files across {subsystem_count} area(s){loc_note})",
                "Checkpointing each group of review fixes cleanly in a fresh local context",
            ]
        else:
            reasons = [
                f"Building locally in {step_count} focused steps on one branch "
                f"({file_count} files across {subsystem_count} area(s){loc_note})",
                "Keeping the story as a single pull request instead of splitting it into separate issues",
            ]
            if invalid_step_reasons and split_depth >= router_cfg.max_split_depth:
                reasons.append(
                    f"Already at maximum split depth ({split_depth}/{router_cfg.max_split_depth}); "
                    f"proceeding with the {step_count}-step local build plan"
                )
        return PreBuildRouteDecision(
            route="multi_step_local_build",
            complexity_score=complexity_score,
            risk_level=risk_level,
            frontier_tier="none",
            reasons=reasons,
            planned_files=file_count,
            subsystems=subsystems,
            estimated_loc=effective_loc,
            split_depth=split_depth,
            build_steps_count=step_count,
        )

    # 4. Truly epic-sized or undecomposed oversized story -> autonomous GitHub split
    if oversized_reasons and router_cfg.auto_split_oversized and split_depth < router_cfg.max_split_depth:
        split_tier: FrontierTierName = (
            "standard" if subsystem_count > router_cfg.local_max_subsystems else "fast"
        )
        provider = config.rescope.provider or DEFAULT_UAT_PROVIDER
        model, effort = resolve_frontier_tier(
            split_tier,
            provider,
            tiers=router_cfg.frontier_tiers,
        )
        reasons = [
            *oversized_reasons,
            "Breaking this story into smaller tasks so each piece can be built reliably",
        ]
        return PreBuildRouteDecision(
            route="auto_split",
            complexity_score=complexity_score,
            risk_level=risk_level,
            frontier_tier=split_tier,
            resolved_model=model,
            resolved_effort=effort,
            reasons=reasons,
            planned_files=file_count,
            subsystems=subsystems,
            estimated_loc=effective_loc,
            split_depth=split_depth,
            build_steps_count=step_count,
        )

    # 5. Initial (non-rework) indivisible atomic story (or max_split_depth reached) that already
    # failed locally once -> Frontier escape. On PR reworks (`is_rework=True`), Step 4 alone
    # governs Merge-rejection escalation so historical pre-PR failures never abort a local PR rework.
    if (
        not is_rework
        and prior_failed_local_runs >= 1
        and (
            is_indivisible
            or split_depth >= router_cfg.max_split_depth
            or not router_cfg.auto_split_oversized
        )
    ):
        if router_cfg.allow_frontier_build_escape and under_daily_cap:
            escape_tier = "deep" if is_crypto_or_auth else "standard"
            provider = config.fallback.provider or DEFAULT_UAT_PROVIDER
            model, effort = resolve_frontier_tier(
                escape_tier,
                provider,
                tiers=router_cfg.frontier_tiers,
            )
            run_word = "time" if prior_failed_local_runs == 1 else "times"
            cap_str = f" ({frontier_builds_today + 1} of {daily_cap} daily limit)" if daily_cap else ""
            reasons = [
                f"This task cannot be split further and failed locally {prior_failed_local_runs} {run_word}",
                f"Escalating build to Frontier assist{cap_str}",
            ]
            if is_crypto_or_auth:
                reasons.append("Touches security/crypto code, so using the deep Frontier tier")
            return PreBuildRouteDecision(
                route="frontier_build_escape",
                complexity_score=complexity_score,
                risk_level=risk_level,
                frontier_tier=escape_tier,
                resolved_model=model,
                resolved_effort=effort,
                reasons=reasons,
                planned_files=file_count,
                subsystems=subsystems,
                estimated_loc=effective_loc,
                split_depth=split_depth,
                build_steps_count=step_count,
            )
        if router_cfg.allow_frontier_build_escape and not under_daily_cap:
            return PreBuildRouteDecision(
                route="needs_human",
                complexity_score=complexity_score,
                risk_level=risk_level,
                frontier_tier="none",
                reasons=[
                    f"This task cannot be split further and failed locally {prior_failed_local_runs} time(s), "
                    f"and the daily Frontier build limit is reached ({frontier_builds_today}/{daily_cap})",
                ],
                planned_files=file_count,
                subsystems=subsystems,
                estimated_loc=effective_loc,
                split_depth=split_depth,
                build_steps_count=step_count,
            )

    # 5. Default: strong bias to local execution
    reasons = []
    if oversized_reasons and split_depth >= router_cfg.max_split_depth:
        reasons.extend(oversized_reasons)
        reasons.append(
            f"Already at maximum split depth ({split_depth}/{router_cfg.max_split_depth}); trying a local build first"
        )
    else:
        reasons.append(
            f"Fits within local build limits ({file_count} files, {subsystem_count} area(s)"
            + (
                f", ~{effective_loc} lines"
                if effective_loc > 0
                else ""
            )
            + ")"
        )
    if is_rework:
        reasons.append("Rework changes routed to local build")

    route: PreBuildRoute = "local_build"
    return PreBuildRouteDecision(
        route=route,
        complexity_score=complexity_score,
        risk_level=risk_level,
        frontier_tier="none",
        reasons=reasons,
        planned_files=file_count,
        subsystems=subsystems,
        estimated_loc=effective_loc,
        split_depth=split_depth,
        build_steps_count=step_count,
    )


def evaluate_pre_merge_route(
    *,
    config: FactoryConfig,
    target_config: TargetRepoConfig,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    changed_files: list[str],
    diff_text: str,
    architect_output: ArchitectOutput | None = None,
    integrity_report: IntegrityCheckReport | None = None,
    qa_command_evidence: list[CommandEvidence] | None = None,
    rework_cycles: int = 0,
    used_fallback_unblock: bool = False,
    merge_round: int = 1,
    provider_override: str | None = None,
    cli_model: str | None = None,
    cli_effort: str | None = None,
) -> PreMergeRouteDecision:
    """Deterministic 0-token Pre-Merge evaluator called after Test + Local Reviews + Accept."""
    router_cfg = config.router
    norm_files = sorted({_normalize_rel_path(f) for f in changed_files if str(f).strip()})
    file_count = len(norm_files)
    additions, deletions = count_diff_loc(diff_text)
    diff_loc = additions + deletions
    eff_round = max(1, int(merge_round))
    is_child_issue = _is_child_or_followup_issue(issue, metadata)
    effective_tier_cap = router_cfg.merge_max_tier
    if is_child_issue:
        effective_tier_cap = cap_frontier_tier(
            effective_tier_cap,
            router_cfg.child_pr_max_merge_tier,
        )

    provider = (
        provider_override
        or metadata.uat.provider
        or target_config.uat.provider
        or config.external_uat.provider
        or DEFAULT_UAT_PROVIDER
    )

    if not router_cfg.enabled:
        legacy_model = (
            cli_model
            or metadata.uat.model
            or target_config.uat.model
            or config.external_uat.model
        )
        legacy_effort = (
            cli_effort
            or metadata.uat.effort
            or target_config.uat.effort
            or config.external_uat.effort
        )
        return PreMergeRouteDecision(
            route="frontier_merge",
            complexity_score=0,
            risk_level="medium",
            frontier_tier="deep",
            resolved_model=legacy_model,
            resolved_effort=legacy_effort,
            consolidated_adversarial_security=False,
            reasons=["Smart routing is disabled; using default Frontier Merge review"],
            diff_loc=diff_loc,
            changed_files_count=file_count,
            rework_cycles=rework_cycles,
            merge_round=eff_round,
        )

    adv_paths_hit = find_matching_paths(norm_files, target_config.adversarial_security_paths)
    protected_paths_hit = find_protected_paths_hit(norm_files, target_config.protected_paths)
    sql_migrations_hit = [f for f in norm_files if is_sql_migration_path(f)]

    risk_surfaces = {
        s.strip().lower()
        for s in (architect_output.risk_surfaces if architect_output is not None else [])
        if str(s).strip()
    }
    adv_surface_triggers = {
        s.strip().lower()
        for s in (
            config.adversarial_security.trigger_on_risk_surfaces
            or list(DEFAULT_ADVERSARIAL_RISK_SURFACES)
        )
        if s.strip()
    }
    matched_adv_surfaces = sorted(risk_surfaces & adv_surface_triggers)

    integrity_failed = integrity_report is not None and not integrity_report.passed
    hygiene_warnings = [
        w for ev in (qa_command_evidence or []) for w in (ev.hygiene_warnings or []) if str(w).strip()
    ]
    has_hygiene_warnings = len(hygiene_warnings) > 0

    explicit_tier: FrontierTierName | None = metadata.uat.tier
    explicit_model = (cli_model or metadata.uat.model or "").strip()
    explicit_effort = (cli_effort or metadata.uat.effort or "").strip().lower()
    explicit_high_effort = explicit_effort in {"high", "xhigh", "max"}
    has_explicit_override = bool(explicit_tier or explicit_model or explicit_effort)
    bypasses_tier_cap = bool(explicit_tier or explicit_model or explicit_high_effort)

    high_risk_reasons: list[str] = []
    if adv_paths_hit:
        high_risk_reasons.append(
            f"Changes touch security-sensitive files: {', '.join(adv_paths_hit[:6])}"
        )
    if matched_adv_surfaces:
        high_risk_reasons.append(
            f"Touches high-risk areas: {', '.join(matched_adv_surfaces)}"
        )
    if integrity_failed and integrity_report is not None:
        high_risk_reasons.append(
            f"Integrity check flagged issues: {integrity_report.summary or len(integrity_report.violations)}"
        )
    if has_hygiene_warnings:
        high_risk_reasons.append(
            f"Tests reported {len(hygiene_warnings)} hygiene warning(s)"
        )
    if explicit_high_effort:
        high_risk_reasons.append(
            f"Issue requested a deep Merge review ({explicit_effort} effort)"
        )

    medium_standard_reasons: list[str] = []
    if protected_paths_hit:
        medium_standard_reasons.append(
            f"Changes touch protected files: {', '.join(protected_paths_hit[:6])}"
        )
    if sql_migrations_hit:
        medium_standard_reasons.append(
            f"Changes include database migrations: {', '.join(sql_migrations_hit[:4])}"
        )

    medium_fast_reasons: list[str] = []
    if router_cfg.local_auto_merge_max_loc > 0 and diff_loc > router_cfg.local_auto_merge_max_loc:
        medium_fast_reasons.append(
            f"Diff is {diff_loc} lines (above the {router_cfg.local_auto_merge_max_loc}-line local auto-merge limit)"
        )
    if router_cfg.local_auto_merge_max_files > 0 and file_count > router_cfg.local_auto_merge_max_files:
        medium_fast_reasons.append(
            f"Changes touch {file_count} files (above the {router_cfg.local_auto_merge_max_files}-file local auto-merge limit)"
        )
    if rework_cycles > router_cfg.local_auto_merge_max_rework_cycles:
        medium_fast_reasons.append(
            f"Needed {rework_cycles} rework cycles, so Frontier is doing the final merge check"
        )
    if used_fallback_unblock:
        medium_fast_reasons.append("Frontier assist was used during Build, so Frontier is doing the final merge check")
    if eff_round >= 2:
        medium_fast_reasons.append(
            f"Follow-up Merge review (round {eff_round}) after earlier requested changes"
        )
    if has_explicit_override and not explicit_high_effort:
        override_parts = []
        if explicit_model:
            override_parts.append(explicit_model)
        if explicit_effort:
            override_parts.append(f"{explicit_effort} effort")
        medium_fast_reasons.append(f"Custom Merge review settings ({', '.join(override_parts)})")

    # Deterministic complexity score (0-100)
    loc_pts = min(
        35,
        int((diff_loc / max(1, router_cfg.local_auto_merge_max_loc or 1000)) * 30),
    )
    file_pts = min(
        25,
        int((file_count / max(1, router_cfg.local_auto_merge_max_files or 12)) * 20),
    )
    rework_pts = min(15, rework_cycles * 7)
    risk_pts = 30 if high_risk_reasons else (15 if medium_standard_reasons else (5 if medium_fast_reasons else 0))
    complexity_score = min(100, loc_pts + file_pts + rework_pts + risk_pts)

    # Explicit per-issue `merge-tier` override takes precedence over router tier caps and local auto-merge
    if explicit_tier is not None:
        consolidated = bool(high_risk_reasons and router_cfg.consolidate_adversarial_and_merge)
        model, effort = resolve_frontier_tier(
            explicit_tier,
            provider,
            tiers=router_cfg.frontier_tiers,
            issue_metadata=metadata,
            model_override=cli_model,
            effort_override=cli_effort,
        )
        reasons = [
            f"Issue explicitly requested a {explicit_tier} Frontier Merge review",
            *high_risk_reasons,
            *medium_standard_reasons,
            *medium_fast_reasons,
        ]
        if consolidated:
            reasons.append("Running a combined Frontier security audit and Merge gate review")
        risk_lvl_explicit: RiskLevel = (
            "high"
            if high_risk_reasons
            else ("medium" if (medium_standard_reasons or medium_fast_reasons) else "low")
        )
        return PreMergeRouteDecision(
            route="frontier_merge",
            complexity_score=complexity_score,
            risk_level=risk_lvl_explicit,
            frontier_tier=explicit_tier,
            resolved_model=model,
            resolved_effort=effort,
            consolidated_adversarial_security=consolidated,
            reasons=reasons,
            diff_loc=diff_loc,
            changed_files_count=file_count,
            rework_cycles=rework_cycles,
            merge_round=eff_round,
        )

    # High Risk -> consolidated Frontier Adversarial Security + Merge at tier `deep`
    # (respecting `router.merge_max_tier` / `router.child_pr_max_merge_tier` unless overridden per issue)
    if high_risk_reasons:
        consolidated = bool(router_cfg.consolidate_adversarial_and_merge)
        high_tier: FrontierTierName = (
            "deep"
            if bypasses_tier_cap
            else cap_frontier_tier("deep", effective_tier_cap)
        )
        model, effort = resolve_frontier_tier(
            high_tier,
            provider,
            tiers=router_cfg.frontier_tiers,
            issue_metadata=metadata,
            model_override=cli_model,
            effort_override=cli_effort,
        )
        reasons = list(high_risk_reasons)
        if high_tier != "deep":
            if is_child_issue and router_cfg.child_pr_max_merge_tier == high_tier and router_cfg.merge_max_tier == "deep":
                reasons.append(
                    f"Capped child PR Merge review at {high_tier} tier "
                    "(final User Story review uses deep tier)"
                )
            else:
                reasons.append(
                    f"Capped per-issue PR Merge review at {high_tier} tier per router config"
                )
        if consolidated:
            reasons.append(
                "Running a combined Frontier security audit and Merge gate review"
            )
        else:
            reasons.append(f"High-risk pull request routed to a {high_tier} Frontier Merge review")
        return PreMergeRouteDecision(
            route="frontier_merge",
            complexity_score=complexity_score,
            risk_level="high",
            frontier_tier=high_tier,
            resolved_model=model,
            resolved_effort=effort,
            consolidated_adversarial_security=consolidated,
            reasons=reasons,
            diff_loc=diff_loc,
            changed_files_count=file_count,
            rework_cycles=rework_cycles,
            merge_round=eff_round,
        )

    # Medium Risk (or local_auto_merge disabled) -> Frontier Merge at `fast` or `standard`, escalating on retry
    if medium_standard_reasons or medium_fast_reasons or not router_cfg.local_auto_merge_enabled:
        base_tier: FrontierTierName = (
            "standard"
            if (medium_standard_reasons or explicit_effort == "medium")
            else "fast"
        )
        final_tier: FrontierTierName = base_tier
        reasons = [*medium_standard_reasons, *medium_fast_reasons]
        if not router_cfg.local_auto_merge_enabled and not reasons:
            reasons.append("Local auto-merge is disabled, so Frontier is reviewing this PR before merge")
        if eff_round >= 2 and router_cfg.escalate_tier_on_retry:
            escalated = escalate_frontier_tier(base_tier, steps=eff_round - 1)
            final_tier = (
                escalated
                if bypasses_tier_cap
                else cap_frontier_tier(escalated, effective_tier_cap)
            )
            if final_tier != base_tier:
                reasons.append(
                    f"Using a stronger Frontier model ({final_tier}) for Merge round {eff_round}"
                )
        elif not bypasses_tier_cap:
            final_tier = cap_frontier_tier(final_tier, effective_tier_cap)
        model, effort = resolve_frontier_tier(
            final_tier,
            provider,
            tiers=router_cfg.frontier_tiers,
            issue_metadata=metadata,
            model_override=cli_model,
            effort_override=cli_effort,
        )
        risk_lvl: RiskLevel = "medium" if (medium_standard_reasons or medium_fast_reasons) else "low"
        return PreMergeRouteDecision(
            route="frontier_merge",
            complexity_score=complexity_score,
            risk_level=risk_lvl,
            frontier_tier=final_tier,
            resolved_model=model,
            resolved_effort=effort,
            consolidated_adversarial_security=False,
            reasons=reasons,
            diff_loc=diff_loc,
            changed_files_count=file_count,
            rework_cycles=rework_cycles,
            merge_round=eff_round,
        )

    # Low Risk -> Autonomous Local Auto-Merge (0 Frontier tokens!)
    route: PreMergeRoute = "local_auto_merge"
    tier_none: FrontierTier = "none"
    return PreMergeRouteDecision(
        route=route,
        complexity_score=complexity_score,
        risk_level="low",
        frontier_tier=tier_none,
        resolved_model="",
        resolved_effort="",
        consolidated_adversarial_security=False,
        reasons=[
            f"Small, low-risk change ({diff_loc} lines across {file_count} files) with clean tests "
            "and no sensitive paths — auto-merging locally without Frontier"
        ],
        diff_loc=diff_loc,
        changed_files_count=file_count,
        rework_cycles=rework_cycles,
        merge_round=eff_round,
    )
