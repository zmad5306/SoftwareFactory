"""Bounded self-assessment and self-healing gate before escalating to `status:needs-human`.

Strictly enforces two invariants:
1. Never exceeds the configured Frontier daily budget (`max_frontier_builds_per_day`) or per-issue
   self-heal cap (`self_heal.max_heals_per_issue`).
2. Never stagnates in an identical loop — every autonomous heal action changes strategy
   (transient retry, plan-cache invalidation + replan, or 1 surgical Frontier assist recovery)
   and explicitly flags suspected VibeFab harness/factory bugs so developers spot them immediately.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel

FailureBucket = Literal[
    "transient_infra",
    "near_finish_code",
    "plan_or_scope_mismatch",
    "sandbox_tooling_gap",
    "factory_harness_bug",
    "human_decision_required",
]

SelfHealAction = Literal[
    "retry_requeue",
    "frontier_assist_recovery",
    "invalidate_plan_and_requeue",
    "escalate_needs_human",
]

SELF_HEAL_COMMENT_MARKER = "<!-- vibefab-self-heal -->"


class SelfHealAssessment(BaseModel):
    """Structured deterministic triage decision produced before escalating an issue."""

    bucket: FailureBucket
    heal_action: SelfHealAction
    suspected_factory_bug: bool = False
    factory_bug_signature: str = ""
    plain_english_diagnosis: str
    plain_english_action: str
    prior_self_heals: int = 0
    max_self_heals: int = 1


_SANDBOX_TOOLING_GAP_RE = re.compile(
    r"(?:\[Sandbox Tooling Gap\]|sandbox[ _]tooling[ _]gap|"
    r"missing (?:rust target|pkg-config|c header|native linker library|build/codegen cli tool) .* in sandbox container)",
    re.I,
)

_TRANSIENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rate_limit", re.compile(r"\b(?:429|rate[ _-]?limit|quota exceeded|too many requests)\b", re.I)),
    ("upstream_5xx", re.compile(r"\b(?:502|503|504|bad gateway|service unavailable|gateway timeout)\b", re.I)),
    ("network_reset", re.compile(r"(?:connection reset|connection refused|timed out|read timeout|broken pipe|eof occurred)", re.I)),
    ("git_lock_or_race", re.compile(r"(?:index\.lock|non-fast-forward|failed to push some refs|could not lock|unable to create .*\.lock)", re.I)),
    ("merge_conflict_race", re.compile(r"(?:merge conflict|not mergeable|pull request is not mergeable|head branch was modified)", re.I)),
    ("docker_hiccup", re.compile(r"(?:cannot connect to the docker daemon|container .* is not running|docker .* exited unexpectedly)", re.I)),
)

_FACTORY_BUG_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "sandbox_safety_bug",
        "The sandbox safety guard blocked a command inside the workspace (likely a VibeFab path/sandbox bug).",
        re.compile(r"SAFETY_ERROR:|outside (?:the )?(?:worktree|workspace)", re.I),
    ),
    (
        "toolchain_preflight_error",
        "A required build/test executable was missing on the factory host PATH.",
        re.compile(r"Environment toolchain preflight failed|not found on PATH", re.I),
    ),
    (
        "llm_json_schema_failure",
        "The model repeatedly returned malformed structured JSON that VibeFab could not repair.",
        re.compile(r"(?:failed to parse .* json|json[_ ]repair|validation error for |did not match schema)", re.I),
    ),
    (
        "pipeline_runtime_exception",
        "An unexpected Python exception occurred inside the VibeFab pipeline.",
        re.compile(
            r"(?:Traceback \(most recent call last\)|AttributeError:|TypeError:|KeyError:|"
            r"UnboundLocalError:|ImportError:|ModuleNotFoundError:|cannot import name )",
            re.I,
        ),
    ),
)

_PLAN_MISMATCH_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "zero_edit_rework_loop",
        "Build finished without editing any files — the saved plan or feedback loop stalled.",
        re.compile(r"zero file modifications|made zero edits|no file changes", re.I),
    ),
    (
        "plan_allowlist_mismatch",
        "Build needed to edit a file outside the saved Plan allowlist.",
        re.compile(r"(?:not in (?:the )?(?:plan|write) allowlist|write allowlist blocked)", re.I),
    ),
)

_NEAR_FINISH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"Exceeded max external UAT rework rounds", re.I),
    re.compile(r"Exceeded maximum rework cycles", re.I),
    re.compile(r"Pipeline stalled:.*consecutive cycle", re.I),
    re.compile(r"Build exhausted its turn without passing local verification", re.I),
    re.compile(r"Merge gate requested changes", re.I),
)

_HUMAN_ONLY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:missing (?:secret|api key|credential|token)|unauthorized|401|403 forbidden)", re.I),
    re.compile(r"(?:DATABASE_URL must be set|environment variable .* must be set|CONFORMANCE FAILURE: .* must be set)", re.I),
    re.compile(r"(?:contradictory|ambiguous requirements|product decision required)", re.I),
    re.compile(r"(?:token budget exceeded|cost budget exceeded|wall[- ]clock .* exceeded)", re.I),
)


def assess_failure_for_self_heal(
    *,
    reason: str,
    stage: str = "",
    is_rework: bool = False,
    has_existing_pr: bool = False,
    prior_self_heals: int = 0,
    max_self_heals: int = 1,
    frontier_builds_today: int = 0,
    max_frontier_builds_per_day: int = 3,
    fallback_enabled: bool = True,
    allow_frontier_assist_recovery: bool = True,
    auto_invalidate_plan_cache: bool = True,
) -> SelfHealAssessment:
    """Deterministically classify a failure and decide whether to self-heal or escalate."""
    text = (reason or "").strip()
    can_heal = max_self_heals > 0 and prior_self_heals < max_self_heals
    under_frontier_cap = (
        max_frontier_builds_per_day == 0 or frontier_builds_today < max_frontier_builds_per_day
    )

    # 0. Target-repo custom sandbox Dockerfile tooling gap (distinct from VibeFab harness bugs).
    if _SANDBOX_TOOLING_GAP_RE.search(text):
        return SelfHealAssessment(
            bucket="sandbox_tooling_gap",
            heal_action="escalate_needs_human",
            suspected_factory_bug=False,
            factory_bug_signature="",
            plain_english_diagnosis=(
                "Target repository's custom sandbox Dockerfile is missing required build/test tooling."
            ),
            plain_english_action=(
                "Paused without burning retries — run Frontier Block Resolver to open a "
                "human-reviewable sandbox Dockerfile fix PR, or add the missing package/target "
                "to the repo's sandbox Dockerfile."
            ),
            prior_self_heals=prior_self_heals,
            max_self_heals=max_self_heals,
        )

    # 1. Hard factory/harness bugs: always flag clearly so developers spot them immediately.
    for sig, diag, pat in _FACTORY_BUG_PATTERNS:
        if pat.search(text):
            return SelfHealAssessment(
                bucket="factory_harness_bug",
                heal_action="escalate_needs_human",
                suspected_factory_bug=True,
                factory_bug_signature=sig,
                plain_english_diagnosis=diag,
                plain_english_action=(
                    "Paused and flagged as a suspected VibeFab factory bug so it doesn't waste "
                    "retries or tokens."
                ),
                prior_self_heals=prior_self_heals,
                max_self_heals=max_self_heals,
            )

    # 2. Plan / scope mismatch (including zero-edit rework loops): invalidate cached plan & retry once.
    for sig, diag, pat in _PLAN_MISMATCH_PATTERNS:
        if pat.search(text):
            is_zero_edit = sig == "zero_edit_rework_loop"
            if can_heal and auto_invalidate_plan_cache:
                return SelfHealAssessment(
                    bucket="plan_or_scope_mismatch",
                    heal_action="invalidate_plan_and_requeue",
                    suspected_factory_bug=is_zero_edit,
                    factory_bug_signature=sig if is_zero_edit else "",
                    plain_english_diagnosis=diag,
                    plain_english_action=(
                        "Self-healing: clearing the cached plan and re-queuing once for a fresh "
                        "plan (0 extra Frontier calls)."
                    ),
                    prior_self_heals=prior_self_heals,
                    max_self_heals=max_self_heals,
                )
            return SelfHealAssessment(
                bucket="plan_or_scope_mismatch",
                heal_action="escalate_needs_human",
                suspected_factory_bug=is_zero_edit,
                factory_bug_signature=sig if is_zero_edit else "",
                plain_english_diagnosis=diag,
                plain_english_action=(
                    "Self-heal already attempted once — pausing for human review to avoid looping."
                ),
                prior_self_heals=prior_self_heals,
                max_self_heals=max_self_heals,
            )

    # 3. Transient infra / network / git races -> retry once with 0 Frontier calls.
    for sig, pat in _TRANSIENT_PATTERNS:
        if pat.search(text):
            if can_heal:
                return SelfHealAssessment(
                    bucket="transient_infra",
                    heal_action="retry_requeue",
                    suspected_factory_bug=False,
                    factory_bug_signature="",
                    plain_english_diagnosis=(
                        f"Hit a transient infrastructure or git sync error ({sig.replace('_', ' ')})."
                    ),
                    plain_english_action=(
                        "Self-healing: re-queuing automatically for one clean retry (0 Frontier calls)."
                    ),
                    prior_self_heals=prior_self_heals,
                    max_self_heals=max_self_heals,
                )
            return SelfHealAssessment(
                bucket="transient_infra",
                heal_action="escalate_needs_human",
                suspected_factory_bug=False,
                factory_bug_signature="",
                plain_english_diagnosis=(
                    f"Transient infrastructure error ({sig.replace('_', ' ')}) persisted across retry."
                ),
                plain_english_action=(
                    "Paused after retry failed — check host connectivity, Docker, or GitHub status."
                ),
                prior_self_heals=prior_self_heals,
                max_self_heals=max_self_heals,
            )

    # 4. Explicit human-only / budget blockers -> never loop.
    if any(pat.search(text) for pat in _HUMAN_ONLY_PATTERNS):
        return SelfHealAssessment(
            bucket="human_decision_required",
            heal_action="escalate_needs_human",
            suspected_factory_bug=False,
            factory_bug_signature="",
            plain_english_diagnosis=(
                "Stopped due to a hard budget limit, missing credential, or requirement blocker."
            ),
            plain_english_action=(
                "Paused for human review — review the details below before re-queuing."
            ),
            prior_self_heals=prior_self_heals,
            max_self_heals=max_self_heals,
        )

    # 5. Near-finish code failures (e.g., hit max Merge rounds or local rework cap on concrete findings)
    is_near_finish = any(pat.search(text) for pat in _NEAR_FINISH_PATTERNS) or (
        is_rework and has_existing_pr
    )
    if is_near_finish:
        if can_heal and allow_frontier_assist_recovery and fallback_enabled and under_frontier_cap:
            return SelfHealAssessment(
                bucket="near_finish_code",
                heal_action="frontier_assist_recovery",
                suspected_factory_bug=False,
                factory_bug_signature="",
                plain_english_diagnosis=(
                    "Local builds got close but couldn't close out the final review/check findings "
                    f"within the standard local retry limit (stage: {stage or 'pipeline'})."
                ),
                plain_english_action=(
                    "Self-healing: running one bounded Frontier assist recovery pass on the "
                    "existing branch to land the remaining fix cleanly."
                ),
                prior_self_heals=prior_self_heals,
                max_self_heals=max_self_heals,
            )
        if can_heal and allow_frontier_assist_recovery and fallback_enabled and not under_frontier_cap:
            return SelfHealAssessment(
                bucket="near_finish_code",
                heal_action="escalate_needs_human",
                suspected_factory_bug=False,
                factory_bug_signature="",
                plain_english_diagnosis=(
                    "Local builds couldn't close out the final findings, and the daily Frontier "
                    f"assist cap was reached ({frontier_builds_today}/{max_frontier_builds_per_day})."
                ),
                plain_english_action=(
                    "Paused to protect your daily Frontier budget — re-queue tomorrow or run manually."
                ),
                prior_self_heals=prior_self_heals,
                max_self_heals=max_self_heals,
            )
        return SelfHealAssessment(
            bucket="near_finish_code",
            heal_action="escalate_needs_human",
            suspected_factory_bug=False,
            factory_bug_signature="",
            plain_english_diagnosis=(
                "Code findings persisted even after bounded self-healing recovery."
            ),
            plain_english_action=(
                "Paused for human review so this issue doesn't stagnate or burn more tokens."
            ),
            prior_self_heals=prior_self_heals,
            max_self_heals=max_self_heals,
        )

    # 6. Fallback: unknown failure -> escalate honestly with plain-English wrapper.
    return SelfHealAssessment(
        bucket="human_decision_required",
        heal_action="escalate_needs_human",
        suspected_factory_bug=False,
        factory_bug_signature="",
        plain_english_diagnosis="Run stopped with an uncategorized error.",
        plain_english_action=(
            "Paused for human review — inspect the diagnostic summary below."
        ),
        prior_self_heals=prior_self_heals,
        max_self_heals=max_self_heals,
    )


def format_needs_human_summary(
    assessment: SelfHealAssessment,
    raw_reason: str,
) -> tuple[str, str]:
    """Return `(short_plain_reason, markdown_comment_detail)` for a `needs-human` escalation."""
    if assessment.suspected_factory_bug:
        tag = "[Factory Bug]"
        heading = "### Suspected VibeFab Factory Bug — Paused"
    elif assessment.bucket == "sandbox_tooling_gap":
        tag = "[Sandbox Tooling Gap]"
        heading = "### Sandbox Dockerfile Tooling Gap — Human-Gated Fix Available"
    else:
        tag = "[Human Decision]"
        heading = "### Human Decision Needed — Paused"
    short_raw = " ".join((raw_reason or "").split()).strip()
    if len(short_raw) > 260:
        short_raw = short_raw[:259].rsplit(" ", 1)[0] + "…"
    short_reason = f"{tag} {assessment.plain_english_diagnosis}"
    if short_raw and short_raw.lower() not in assessment.plain_english_diagnosis.lower():
        short_reason = f"{short_reason} ({short_raw})"

    lines = [
        heading,
        f"- **What happened:** {assessment.plain_english_diagnosis}",
        f"- **Next step:** {assessment.plain_english_action}",
    ]
    if assessment.factory_bug_signature:
        lines.append(f"- **Bug signature:** `{assessment.factory_bug_signature}`")
    if raw_reason.strip():
        lines.extend(["", "**Raw Diagnostic:**", raw_reason.strip()[:2500]])
    return short_reason, "\n".join(lines)
