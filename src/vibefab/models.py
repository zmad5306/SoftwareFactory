"""Core domain models and structured handoff artifacts for VibeFab."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import IntEnum, StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

LEGACY_STATUS_LABEL_ALIASES: dict[str, str] = {
    "status:ready-for-uat": "status:ready-for-merge",
}


class StatusLabel(StrEnum):
    """GitHub label state machine values managed by VibeFab."""

    BACKLOG = "status:backlog"
    READY = "status:ready"
    IN_PROGRESS = "status:in-progress"
    READY_FOR_MERGE = "status:ready-for-merge"
    CHANGES_REQUESTED = "status:changes-requested"
    BLOCKED = "status:blocked"
    NEEDS_RESCOPE = "status:needs-rescope"
    TRACKING = "status:tracking"
    NEEDS_HUMAN = "status:needs-human"
    DONE = "status:done"

    # Legacy enum alias pointing to canonical READY_FOR_MERGE.
    READY_FOR_UAT = "status:ready-for-merge"

    @classmethod
    def all_values(cls) -> set[str]:
        return {member.value for member in cls}

    @classmethod
    def all_managed_values(cls) -> set[str]:
        """Return canonical status label values plus legacy status aliases."""
        return cls.all_values() | set(LEGACY_STATUS_LABEL_ALIASES.keys())

    @classmethod
    def from_value(cls, value: str) -> StatusLabel:
        """Parse a canonical or legacy status label string into StatusLabel."""
        normalized = value.strip().lower()
        canonical = LEGACY_STATUS_LABEL_ALIASES.get(normalized, normalized)
        return cls(canonical)

    @classmethod
    def is_ready_for_merge(cls, label: str) -> bool:
        normalized = label.strip().lower()
        return normalized in {cls.READY_FOR_MERGE.value, "status:ready-for-uat"}


class Priority(IntEnum):
    """Issue priority levels where lower integer value means higher priority."""

    P0 = 0
    P1 = 1
    P2 = 2
    P3 = 3

    @classmethod
    def from_label(cls, label: str) -> Priority | None:
        normalized = label.strip().lower()
        mapping = {
            "priority:p0": cls.P0,
            "priority:p1": cls.P1,
            "priority:p2": cls.P2,
            "priority:p3": cls.P3,
            "p0": cls.P0,
            "p1": cls.P1,
            "p2": cls.P2,
            "p3": cls.P3,
        }
        return mapping.get(normalized)

    @property
    def label(self) -> str:
        return f"priority:P{self.value}"


class RoleName(StrEnum):
    """Pipeline phases & specialist review roles (Spec -> Plan -> Build -> Test -> Review -> Accept -> Publish -> Merge)."""

    SPEC = "spec"
    PLAN = "plan"
    BUILD = "build"
    FALLBACK_UNBLOCK = "fallback_unblock"
    TEST = "test"
    CODE_REVIEW = "code_review"
    SECURITY_REVIEW = "security_review"
    ADVERSARIAL_SECURITY = "adversarial_security"
    UX_UI_REVIEW = "ux_ui_review"
    ACCEPT = "accept"
    MERGE = "merge"
    RESCOPER = "rescoper"
    BLOCK_RESOLVER = "block_resolver"
    SUMMARIZER = "summarizer"

    # Legacy enum aliases pointing to canonical phase keys.
    PRODUCT_OWNER = "spec"
    ARCHITECT = "plan"
    DEVELOPER = "build"
    QA_TESTER = "test"
    CODE_REVIEWER = "code_review"
    SECURITY_REVIEWER = "security_review"
    UX_UI_REVIEWER = "ux_ui_review"
    INTERNAL_UAT = "accept"
    EXTERNAL_UAT = "merge"

    @classmethod
    def normalize(cls, value: str | RoleName) -> RoleName:
        if isinstance(value, cls):
            return value
        normalized = str(value).strip().lower()
        legacy = LEGACY_ROLE_NAME_ALIASES.get(normalized)
        if legacy is not None:
            return legacy
        return cls(normalized)


LEGACY_ROLE_NAME_ALIASES: dict[str, RoleName] = {
    "product_owner": RoleName.SPEC,
    "architect": RoleName.PLAN,
    "developer": RoleName.BUILD,
    "fallback": RoleName.FALLBACK_UNBLOCK,
    "unblock": RoleName.FALLBACK_UNBLOCK,
    "qa_tester": RoleName.TEST,
    "qa_gate": RoleName.TEST,
    "code_reviewer": RoleName.CODE_REVIEW,
    "security_reviewer": RoleName.SECURITY_REVIEW,
    "adversarial_security_review": RoleName.ADVERSARIAL_SECURITY,
    "ux_ui_reviewer": RoleName.UX_UI_REVIEW,
    "internal_uat": RoleName.ACCEPT,
    "external_uat": RoleName.MERGE,
    "rescope": RoleName.RESCOPER,
    "resolve_block": RoleName.BLOCK_RESOLVER,
    "block_resolve": RoleName.BLOCK_RESOLVER,
    "ui_summarizer": RoleName.SUMMARIZER,
}


class IssueComment(BaseModel):
    """A comment on a GitHub issue or pull request."""

    id: int
    author: str = ""
    body: str = ""
    created_at: str = ""


class GitHubIssue(BaseModel):
    """Minimal representation of a GitHub issue."""

    number: int
    title: str
    body: str = ""
    state: Literal["open", "closed"] = "open"
    state_reason: str | None = None
    labels: list[str] = Field(default_factory=list)
    html_url: str = ""
    database_id: int | None = None
    comments: list[IssueComment] = Field(default_factory=list)
    is_pull_request: bool = False

    def has_label(self, label: str) -> bool:
        target = label.lower()
        return any(existing.lower() == target for existing in self.labels)


class PullRequestInfo(BaseModel):
    """Minimal representation of a GitHub pull request."""

    number: int
    title: str
    body: str = ""
    head_branch: str
    base_branch: str = "main"
    html_url: str = ""
    state: Literal["open", "closed", "merged"] = "open"
    mergeable: bool | None = None
    mergeable_state: str = ""
    comments: list[IssueComment] = Field(default_factory=list)


class IssueUATConfig(BaseModel):
    """Optional per-issue overrides for the external UAT / acceptance agent."""

    provider: str | None = None
    tier: Literal["fast", "standard", "deep"] | None = None
    model: str | None = None
    effort: str | None = None
    skill: str | None = None

    @property
    def has_overrides(self) -> bool:
        return any(
            value is not None and str(value).strip() != ""
            for value in (self.provider, self.tier, self.model, self.effort, self.skill)
        )


class ParsedIssueMetadata(BaseModel):
    """Structured metadata extracted from issue labels and body."""

    priority: Priority = Priority.P2
    depends_on: list[int] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    uat: IssueUATConfig = Field(default_factory=IssueUATConfig)
    extra: dict[str, Any] = Field(default_factory=dict)


class ScheduledWorkItem(BaseModel):
    """An issue selected by the deterministic scheduler for execution."""

    issue: GitHubIssue
    metadata: ParsedIssueMetadata
    is_rework: bool = False
    existing_pr: PullRequestInfo | None = None


class MergeConflictFile(BaseModel):
    """A single file containing git merge conflict markers."""

    path: str
    content_snippet: str = ""
    hunk_count: int = 0
    conflict_lines: int = 0


class MergeConflictInfo(BaseModel):
    """Structured capture of git merge conflicts when syncing main into a PR branch."""

    base_branch: str = "main"
    conflicting_files: list[MergeConflictFile] = Field(default_factory=list)
    auto_resolved_files: list[str] = Field(default_factory=list)
    main_recent_commits: str = ""
    raw_output: str = ""

    @property
    def has_conflicts(self) -> bool:
        return len(self.conflicting_files) > 0

    @property
    def file_count(self) -> int:
        return len(self.conflicting_files)

    @property
    def total_hunks(self) -> int:
        return sum(cf.hunk_count for cf in self.conflicting_files)

    @property
    def total_conflict_lines(self) -> int:
        return sum(cf.conflict_lines for cf in self.conflicting_files)


class TokenUsage(BaseModel):
    """Token and cost accounting for an LLM call or aggregated run."""

    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def uncached_tokens(self) -> int:
        """Net new (non-KV-cached) prompt tokens plus completion tokens."""
        return max(0, self.prompt_tokens - self.cached_tokens) + self.completion_tokens

    def add(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            estimated_cost_usd=round(self.estimated_cost_usd + other.estimated_cost_usd, 6),
        )


class ThroughputStats(BaseModel):
    """Output token generation throughput (tokens/sec) for a run or aggregated across an issue."""

    avg_tokens_per_second: float = 0.0
    max_tokens_per_second: float = 0.0
    generation_seconds: float = 0.0
    timed_completion_tokens: int = 0
    samples: int = 0



# ---------------------------------------------------------------------------
# Structured Role Handoff Artifacts (passed cleanly across fresh contexts)
# ---------------------------------------------------------------------------


class ProductOwnerOutput(BaseModel):
    """Structured handoff produced by the Product Owner role."""

    decision: Literal["proceed", "blocked", "needs_rescope"] = "proceed"
    summary: str = ""
    acceptance_criteria: list[str] = Field(default_factory=list)
    out_of_scope: list[str] = Field(default_factory=list)
    blocked_reason: str = ""
    missing_prerequisites: list[str] = Field(default_factory=list)
    scope_issues: list[str] = Field(default_factory=list)
    suggested_splits: list[str] = Field(default_factory=list)


class BuildStep(BaseModel):
    """Single seam-aligned implementation step executed in a fresh local Build context."""

    step_id: str
    title: str
    goal: str
    files_to_modify: list[str] = Field(default_factory=list)
    invariants: list[str] = Field(default_factory=list)
    targeted_test_command: str = ""
    estimated_loc: int | None = None


class ArchitectOutput(BaseModel):
    """Structured handoff produced by the Architect role."""

    decision: Literal["proceed", "blocked", "needs_rescope"] = "proceed"
    plan_summary: str = ""
    files_to_modify: list[str] = Field(default_factory=list)
    test_plan: list[str] = Field(default_factory=list)
    build_brief: list[str] = Field(default_factory=list)
    targeted_test_command: str = ""
    build_steps: list[BuildStep] = Field(default_factory=list)
    risk_surfaces: list[str] = Field(default_factory=list)
    conflict_resolution_strategy: str = ""
    blocked_reason: str = ""
    missing_prerequisites: list[str] = Field(default_factory=list)
    scope_issues: list[str] = Field(default_factory=list)
    suggested_splits: list[str] = Field(default_factory=list)

    @field_validator("risk_surfaces", mode="before")
    @classmethod
    def _normalize_risk_surfaces(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        normalized: list[str] = []
        seen: set[str] = set()
        for item in value:
            cleaned = str(item or "").strip().lower()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized


class CommandEvidence(BaseModel):
    """Captured output of a deterministic verification command."""

    name: str
    command: str
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_seconds: float = 0.0
    test_scope: Literal["", "targeted", "full"] = ""
    hygiene_warnings: list[str] = Field(default_factory=list)
    slow_tests: list[dict[str, Any]] = Field(default_factory=list)
    sandbox_tooling_gap: dict[str, Any] | None = None

    @property
    def passed(self) -> bool:
        return self.exit_code == 0


class DeveloperOutput(BaseModel):
    """Structured handoff produced by the Developer role."""

    summary: str = ""
    files_changed: list[str] = Field(default_factory=list)
    conflicts_resolved: bool = False
    local_checks_passed: bool = False
    command_evidence: list[CommandEvidence] = Field(default_factory=list)
    failures: list[str] = Field(default_factory=list)
    notes: str = ""
    completed_step_ids: list[str] = Field(default_factory=list)


class CodeReviewFinding(BaseModel):
    """Single actionable finding from a specialist reviewer."""

    severity: Literal["critical", "major", "minor"] = "major"
    file: str = ""
    line: int | None = None
    message: str = ""
    suggestion: str = ""


class CodeReviewOutput(BaseModel):
    """Structured verdict produced by a fresh-context specialist reviewer."""

    decision: Literal["approve", "reject"] = "approve"
    summary: str = ""
    findings: list[CodeReviewFinding] = Field(default_factory=list)


class ReviewRoutingPlan(BaseModel):
    """Deterministic specialist reviewer selection based on diff paths and risk surfaces."""

    reviewers: list[RoleName] = Field(default_factory=lambda: [RoleName.CODE_REVIEWER])
    touched_files: list[str] = Field(default_factory=list)
    protected_paths_hit: list[str] = Field(default_factory=list)
    reasons: dict[str, str] = Field(default_factory=dict)
    adversarial_security_required: bool = False
    adversarial_security_paths_hit: list[str] = Field(default_factory=list)
    adversarial_security_reasons: list[str] = Field(default_factory=list)


class SpecialistReviewBundle(BaseModel):
    """Aggregated verdicts across all conditionally triggered specialist reviewers."""

    decision: Literal["approve", "reject"] = "approve"
    routing: ReviewRoutingPlan = Field(default_factory=ReviewRoutingPlan)
    reviews: dict[str, CodeReviewOutput] = Field(default_factory=dict)
    summary: str = ""


class IntegrityViolation(BaseModel):
    """Single deterministic diff integrity violation (conformance carve-out or production stub)."""

    kind: Literal["conformance_carve_out", "production_stub"]
    severity: Literal["critical", "major"] = "critical"
    file: str
    line: int | None = None
    symbol: str = ""
    message: str
    snippet: str = ""


class IntegrityCheckReport(BaseModel):
    """Structured result of deterministic conformance anti-carve-out and production stub checks."""

    passed: bool = True
    checked_files: list[str] = Field(default_factory=list)
    conformance_files_checked: list[str] = Field(default_factory=list)
    violations: list[IntegrityViolation] = Field(default_factory=list)
    summary: str = ""


class UIVerificationScreenshot(BaseModel):
    """Metadata for a single captured headless UI verification screenshot."""

    filename: str
    label: str = ""
    route: str = ""
    viewport: str = ""
    width: int | None = None
    height: int | None = None
    relative_path: str = ""


class UIRouteProbeResult(BaseModel):
    """Per-route/viewport probe outcome in headless web UI verification."""

    route: str
    url: str = ""
    viewport: str = ""
    width: int = 1280
    height: int = 800
    http_status: int | None = None
    title: str = ""
    console_errors: list[str] = Field(default_factory=list)
    page_errors: list[str] = Field(default_factory=list)
    broken_images: list[str] = Field(default_factory=list)
    has_horizontal_overflow: bool = False
    screenshot: str | None = None
    passed: bool = True
    error: str = ""


class UIVerificationReport(BaseModel):
    """Structured headless UI verification report persisted alongside run artifacts."""

    enabled: bool = True
    executed: bool = True
    skipped_reason: str = ""
    mode: Literal["web", "desktop"] = "web"
    backend: str = "worktree"
    passed: bool = True
    summary: str = ""
    url: str = ""
    routes_checked: list[UIRouteProbeResult] = Field(default_factory=list)
    console_errors: list[str] = Field(default_factory=list)
    page_errors: list[str] = Field(default_factory=list)
    failures: list[str] = Field(default_factory=list)
    screenshots: list[UIVerificationScreenshot] = Field(default_factory=list)
    command_evidence: list[CommandEvidence] = Field(default_factory=list)
    duration_seconds: float = 0.0
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class QATestOutput(BaseModel):
    """Structured verdict and evidence produced by the QA Tester role."""

    decision: Literal["pass", "fail"] = "pass"
    summary: str = ""
    command_evidence: list[CommandEvidence] = Field(default_factory=list)
    ui_verification: UIVerificationReport | None = None
    integrity_report: IntegrityCheckReport | None = None
    failures: list[str] = Field(default_factory=list)
    notes: str = ""


class UATCriterionResult(BaseModel):
    """Per-criterion or alignment check from the Accept phase."""

    criterion: str
    passed: bool
    evidence: str = ""
    file_path: str = ""
    required_fix: str = ""


class InternalUATOutput(BaseModel):
    """Final internal acceptance verdict before opening/updating a PR."""

    decision: Literal["accept", "reject"] = "accept"
    summary: str = ""
    criteria_results: list[UATCriterionResult] = Field(default_factory=list)
    alignment_checks: list[UATCriterionResult] = Field(default_factory=list)
    feedback: str = ""


PlanRoute = Literal["local_plan", "frontier_plan"]
PreBuildRoute = Literal[
    "local_build",
    "multi_step_local_build",
    "auto_split",
    "frontier_build_escape",
    "needs_human",
]
PreMergeRoute = Literal["local_auto_merge", "frontier_merge"]
RiskLevel = Literal["low", "medium", "high"]
FrontierTier = Literal["none", "fast", "standard", "deep"]


class PlanRouteDecision(BaseModel):
    """Deterministic 0-token Pre-Plan (Planner vs. Worker) Router decision record."""

    route: PlanRoute = "local_plan"
    risk_level: RiskLevel = "low"
    frontier_tier: FrontierTier = "none"
    resolved_model: str = ""
    resolved_effort: str = ""
    reasons: list[str] = Field(default_factory=list)
    matched_paths: list[str] = Field(default_factory=list)
    matched_risk_signals: list[str] = Field(default_factory=list)
    prior_failed_local_runs: int = 0
    is_rework: bool = False


class PreBuildRouteDecision(BaseModel):
    """Deterministic 0-token Pre-Build Complexity & Risk Router decision record."""

    route: PreBuildRoute = "local_build"
    complexity_score: int = Field(default=0, ge=0, le=100)
    risk_level: RiskLevel = "low"
    frontier_tier: FrontierTier = "none"
    resolved_model: str = ""
    resolved_effort: str = ""
    consolidated_adversarial_security: bool = False
    reasons: list[str] = Field(default_factory=list)
    planned_files: int = 0
    subsystems: list[str] = Field(default_factory=list)
    estimated_loc: int = 0
    split_depth: int = 0
    build_steps_count: int = 0


class PreMergeRouteDecision(BaseModel):
    """Deterministic 0-token Pre-Merge Complexity & Risk Router decision record."""

    route: PreMergeRoute = "local_auto_merge"
    complexity_score: int = Field(default=0, ge=0, le=100)
    risk_level: RiskLevel = "low"
    frontier_tier: FrontierTier = "none"
    resolved_model: str = ""
    resolved_effort: str = ""
    consolidated_adversarial_security: bool = False
    reasons: list[str] = Field(default_factory=list)
    diff_loc: int = 0
    changed_files_count: int = 0
    rework_cycles: int = 0
    merge_round: int = 1


class RunRouterDecisions(BaseModel):
    """Container persisting Plan, Pre-Build, and Pre-Merge router decisions for a run."""

    plan: PlanRouteDecision | None = None
    pre_build: PreBuildRouteDecision | None = None
    pre_merge: PreMergeRouteDecision | None = None


class RunSummary(BaseModel):
    """Summary of a completed factory run for a single issue."""

    run_id: str
    target_repo: str = ""
    issue_number: int
    issue_title: str
    is_rework: bool
    final_status: StatusLabel
    branch_name: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    rework_cycles: int = 0
    usage: TokenUsage = Field(default_factory=TokenUsage)
    throughput: ThroughputStats = Field(default_factory=ThroughputStats)
    reason: str = ""
    sandbox_backend: str = "worktree"
    sandbox_services: list[str] = Field(default_factory=list)
    sandbox_tooling_gaps: list[dict[str, Any]] = Field(default_factory=list)
    router_decisions: RunRouterDecisions | None = None
    started_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    finished_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    @field_validator("final_status", mode="before")
    @classmethod
    def _normalize_final_status(cls, value: Any) -> Any:
        if isinstance(value, str):
            return StatusLabel.from_value(value)
        return value
