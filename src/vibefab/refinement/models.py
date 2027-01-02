"""Pydantic data models and JSON schemas for the VibeFab Refinement Studio."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from vibefab.models import TokenUsage

RefinementStage = Literal[
    "intake",
    "grounding",
    "clarifying",
    "slicing",
    "dor_audit",
    "ready_to_publish",
    "published",
]

RefinementMode = Literal["idea", "bug", "security", "existing_issue", "refactor"]
RefinementDepth = Literal["auto", "fast", "guided", "full"]
RefinementGroundingMode = Literal["deterministic", "local", "frontier"]
ADRPolicyMode = Literal["auto", "adr_pr_first", "inline_with_stories"]
GateStatus = Literal["pass", "warn", "fail"]

DOR_GATE_DEFINITIONS: tuple[tuple[int, str, str], ...] = (
    (1, "PR Size", "Single PR sized? Cleanly reviewable & mergeable as one green PR."),
    (2, "DAG Deps", "Dependencies explicit & acyclic? Sequence numbers match dependency order."),
    (3, "No Ambiguity", "Zero architectural ambiguity? Contracts, error codes, & locks specified."),
    (4, "Real Paths", "Exact target modules named and grounded against origin/main?"),
    (5, "Frozen", "Non-Goals & Frozen Boundaries explicitly stated?"),
    (6, "Adversarial", "At least 3 concrete negative/adversarial failure modes listed?"),
    (7, "Objective AC", "Objective, machine-verifiable Acceptance Criteria (zero vague prose)?"),
    (8, "PR Collisions", "No hidden collision with active open PRs (sequenced or rebase-noted)?"),
    (9, "Verify Cmds", "Exact repo verification commands (lint/typecheck/test/audit) stated?"),
    (10, "Meta/Sanitize", "Labels, Milestone, Epic link, [Story] prefix & sanitization clean?"),
)


class CandidateModule(BaseModel):
    path: str
    role: str = ""
    pattern_notes: str = ""
    exists_on_main: bool = True


class SequenceCounter(BaseModel):
    name: str
    current_max: str = ""
    next_available: str = ""
    location: str = ""


class OpenPRCollision(BaseModel):
    pr_number: int
    issue_number: int | None = None
    pr_title: str = ""
    severity: Literal["direct", "soft", "clear"] = "soft"
    overlapping_paths: list[str] = Field(default_factory=list)
    recommendation: str = ""
    pinned_dependency: bool = False


class FrozenBoundaryItem(BaseModel):
    path: str
    source: str = ".factory.yml"
    reason: str = ""


class ADRAssessment(BaseModel):
    recommended: bool = False
    reasons: list[str] = Field(default_factory=list)
    suggested_adr_path: str = ""


class GroundingReport(BaseModel):
    """Stage 2 output produced by deterministic/local probes or `factory-repo-scout`."""

    base_sha: str = ""
    detected_stack: str = "generic"
    grounding_mode: RefinementGroundingMode | None = None
    discovered_agent_files: list[str] = Field(default_factory=list)
    overlay_skill: str | None = None
    factory_yml_found: bool = False
    candidate_modules: list[CandidateModule] = Field(default_factory=list)
    sequence_counters: list[SequenceCounter] = Field(default_factory=list)
    open_pr_collisions: list[OpenPRCollision] = Field(default_factory=list)
    frozen_boundaries: list[FrozenBoundaryItem] = Field(default_factory=list)
    verification_commands: dict[str, str] = Field(default_factory=dict)
    adr_assessment: ADRAssessment = Field(default_factory=ADRAssessment)
    summary: str = ""


class DecisionOption(BaseModel):
    id: str
    label: str
    pros: list[str] = Field(default_factory=list)
    cons: list[str] = Field(default_factory=list)
    recommended: bool = False


class DecisionCard(BaseModel):
    id: str
    title: str
    category: str = "architecture"
    question: str
    why_it_matters: str = ""
    options: list[DecisionOption] = Field(default_factory=list)
    selected_option_id: str | None = None
    custom_answer: str = ""


class ADRProposal(BaseModel):
    required: bool = False
    path: str = ""
    title: str = ""
    markdown: str = ""


class GrillExchange(BaseModel):
    """One answered Q&A turn in a Stage 3 Grill Me design-tree interview."""

    turn: int
    branch: str = ""
    question: DecisionCard
    codebase_context: str = ""
    answer_summary: str = ""
    answered_at: str = ""


class GrillInterviewState(BaseModel):
    """Persistent state of an interactive Stage 3 Grill Me interview (`vibefab-grill-me`)."""

    active: bool = False
    completed: bool = False
    wrapped_up_early: bool = False
    turn_count: int = 0
    current_branch: str = ""
    current_question: DecisionCard | None = None
    current_codebase_context: str = ""
    resolved_branches: list[str] = Field(default_factory=list)
    remaining_branches: list[str] = Field(default_factory=list)
    exchanges: list[GrillExchange] = Field(default_factory=list)
    shared_understanding_summary: str = ""
    skill_used: str = "vibefab-grill-me"


class GrillTurnResponse(BaseModel):
    """Structured JSON payload returned by a single `vibefab-grill-me` turn."""

    interview_complete: bool = False
    current_branch: str = ""
    codebase_context: str = ""
    current_question: DecisionCard | None = None
    resolved_branches: list[str] = Field(default_factory=list)
    remaining_branches: list[str] = Field(default_factory=list)
    shared_understanding_summary: str = ""
    inline_technical_decisions: list[str] = Field(default_factory=list)
    adr_proposal: ADRProposal = Field(default_factory=ADRProposal)


class RefinementPlan(BaseModel):
    """Stage 3 output produced by `vibefab-arch-refiner` or `vibefab-grill-me`."""

    needs_human_input: bool = False
    decision_cards: list[DecisionCard] = Field(default_factory=list)
    inline_technical_decisions: list[str] = Field(default_factory=list)
    adr_proposal: ADRProposal = Field(default_factory=ADRProposal)
    grill: GrillInterviewState | None = None


class DraftStory(BaseModel):
    """Canonical structured Story card ready for visual editing, DoR auditing, and GitHub publishing."""

    key: str
    title: str
    layer: str = "Core"
    wave: int = 1
    parallel_lane: str = "Main"
    depends_on_keys: list[str] = Field(default_factory=list)
    depends_on_issues: list[int] = Field(default_factory=list)
    reserved_sequence: str = ""
    priority: Literal["P0", "P1", "P2", "P3"] = "P1"
    labels: list[str] = Field(default_factory=lambda: ["story"])
    merge_model: str | None = None
    merge_effort: str | None = None
    estimated_scope: str = ""
    problem_goal: str = ""
    target_modules: list[str] = Field(default_factory=list)
    contract_spec: str = ""
    invariants: list[str] = Field(default_factory=list)
    non_goals: list[str] = Field(default_factory=list)
    frozen_boundaries: list[str] = Field(default_factory=list)
    adversarial_edge_cases: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    verification_commands: list[str] = Field(default_factory=list)


class DraftEpic(BaseModel):
    create_epic: bool = True
    title: str = ""
    summary: str = ""
    milestone: str = ""
    labels: list[str] = Field(default_factory=lambda: ["epic"])
    adr_reference: str = ""


class RefinementDraft(BaseModel):
    """Stage 4 output produced by `factory-story-slicer`."""

    epic: DraftEpic = Field(default_factory=DraftEpic)
    stories: list[DraftStory] = Field(default_factory=list)
    rationale: str = ""


class AutoFixPatch(BaseModel):
    """Compact surgical patch returned by DoR auto-fix or non-split single-story refine."""

    patched_stories: list[DraftStory] = Field(default_factory=list)
    epic: DraftEpic | None = None
    fix_notes: list[str] = Field(default_factory=list)


class DoRGateResult(BaseModel):
    gate_id: int
    status: GateStatus = "pass"
    source: Literal["deterministic", "auditor", "hybrid"] = "hybrid"
    evidence: str = ""
    fix_hint: str = ""


class StoryDoRReport(BaseModel):
    story_key: str
    passed: bool = True
    gates: list[DoRGateResult] = Field(default_factory=list)


class SanitizationFinding(BaseModel):
    story_key: str
    pattern: str
    matched_text: str


class SanitizationResult(BaseModel):
    passed: bool = True
    findings: list[SanitizationFinding] = Field(default_factory=list)


class DoRAuditReport(BaseModel):
    """Stage 5 hybrid 10-Point Definition-of-Ready audit report."""

    overall_passed: bool = False
    failing_gate_count: int = 0
    warning_gate_count: int = 0
    stories: list[StoryDoRReport] = Field(default_factory=list)
    sanitization: SanitizationResult = Field(default_factory=SanitizationResult)
    summary: str = ""
    auditor_model: str = ""


class PublishMutationItem(BaseModel):
    order: int
    kind: Literal[
        "ensure_labels",
        "ensure_milestone",
        "create_adr_pr",
        "create_epic",
        "create_story",
        "update_story",
        "link_sub_issue",
        "update_epic_checklist",
        "supersede_source_issue",
        "link_audit_findings",
    ]
    label: str
    detail: str = ""
    story_key: str | None = None


class CreatedIssueRef(BaseModel):
    key: str
    number: int
    title: str
    html_url: str = ""
    is_epic: bool = False


class PublishResult(BaseModel):
    dry_run: bool = False
    queue_label: str = "status:ready"
    adr_mode: str = "adr_pr_first"
    mutations: list[PublishMutationItem] = Field(default_factory=list)
    epic_issue: CreatedIssueRef | None = None
    story_issues: list[CreatedIssueRef] = Field(default_factory=list)
    adr_pr_number: int | None = None
    adr_pr_url: str = ""
    sub_issues_linked: int = 0
    milestone_number: int | None = None
    labels_created: list[str] = Field(default_factory=list)
    updated_source_issue: int | None = None
    superseded_source_issue: int | None = None
    rewired_dependents: list[int] = Field(default_factory=list)
    linked_audit_id: str | None = None
    linked_audit_finding_ids: list[str] = Field(default_factory=list)


class RefinementLesson(BaseModel):
    id: str
    repo_full_name: str
    title: str
    rule_text: str
    applies_to_globs: list[str] = Field(default_factory=list)
    adversarial_test_template: str = ""
    evidence_run_ids: list[str] = Field(default_factory=list)
    evidence_summary: str = ""
    occurrences: int = 1
    status: Literal["pending", "promoted", "dismissed"] = "pending"
    promoted_target: str = ".agents/skills/vibefab-refinement/references/learned-invariants.md"
    promoted_pr_url: str = ""
    created_at: str = ""


class LessonHarvestReport(BaseModel):
    proposals: list[RefinementLesson] = Field(default_factory=list)
    summary: str = ""


class RefinementTurnRecord(BaseModel):
    id: int | None = None
    session_id: str
    stage: str
    provider: str
    model: str
    effort: str
    skill_used: str = ""
    conversation_id: str = ""
    duration_seconds: float = 0.0
    usage: TokenUsage = Field(default_factory=TokenUsage)
    status: Literal["ok", "error", "canceled"] = "ok"
    error_message: str = ""
    created_at: str = ""


class RefinementSession(BaseModel):
    """Persistent state for one Refinement Studio session."""

    id: str
    repo_full_name: str
    base_branch: str = "main"
    base_sha: str = ""
    title: str
    mode: RefinementMode = "idea"
    refinement_depth: RefinementDepth = "fast"
    raw_input: str = ""
    source_issue_number: int | None = None
    source_audit_id: str | None = None
    source_audit_finding_ids: list[str] = Field(default_factory=list)
    adr_policy: ADRPolicyMode = "auto"
    sanitization_enabled: bool = False
    grill_enabled: bool = False
    stage: RefinementStage = "intake"
    active_stage_running: str | None = None
    last_error: str | None = None
    provider: str = "antigravity"
    model: str = "gemini-4-neon"
    effort: str = "high"
    overlay_skill: str | None = None
    frontier_conversation_id: str = ""
    grounding: GroundingReport | None = None
    refinement: RefinementPlan | None = None
    adr_mode_selected: Literal["adr_pr_first", "inline_with_stories"] = "adr_pr_first"
    draft: RefinementDraft | None = None
    dor_report: DoRAuditReport | None = None
    dor_fix_history: list[str] = Field(default_factory=list)
    publish_result: PublishResult | None = None
    activities: list[dict[str, Any]] = Field(default_factory=list)
    total_usage: TokenUsage = Field(default_factory=TokenUsage)
    created_at: str = ""
    updated_at: str = ""


def render_story_markdown(
    story: DraftStory,
    *,
    epic_number: int | None = None,
    epic_title: str = "",
    resolved_deps: list[int] | None = None,
    adr_reference: str = "",
    source_audit_id: str | None = None,
    source_audit_finding_ids: list[str] | None = None,
) -> str:
    """Render a DraftStory into the Canonical VibeFab GitHub Issue Card Markdown."""
    dep_tokens: list[str] = []
    if resolved_deps is not None:
        dep_tokens = [f"#{n}" for n in dict.fromkeys(resolved_deps)]
    else:
        dep_tokens = [f"#<{k}>" for k in story.depends_on_keys] + [
            f"#{n}" for n in story.depends_on_issues
        ]

    cleaned_audit_id = (source_audit_id or "").strip() or None
    cleaned_fids = list(
        dict.fromkeys(fid.strip() for fid in (source_audit_finding_ids or []) if fid and fid.strip())
    )

    meta_lines = ["<!-- vibefab-meta", f"depends_on: [{', '.join(dep_tokens)}]"]
    if cleaned_audit_id:
        meta_lines.append(f"audit_id: {cleaned_audit_id}")
    if cleaned_fids:
        meta_lines.append(f"audit_findings: [{', '.join(cleaned_fids)}]")
    if story.merge_model or story.merge_effort:
        meta_lines.append("merge:")
        if story.merge_model:
            meta_lines.append(f"  model: {story.merge_model}")
        if story.merge_effort:
            meta_lines.append(f"  effort: {story.merge_effort}")
    meta_lines.append("-->")

    header_parts: list[str] = []
    if epic_number is not None:
        header_parts.append(f"Parent Epic: #{epic_number}")
    elif epic_title:
        header_parts.append(f"Parent Epic: #<epic> ({epic_title})")
    header_parts.append(f"Depends on: {', '.join(dep_tokens) if dep_tokens else 'None'}")

    audit_header_lines: list[str] = []
    if cleaned_audit_id or cleaned_fids:
        parts: list[str] = []
        if cleaned_audit_id:
            parts.append(f"`{cleaned_audit_id}`")
        if cleaned_fids:
            fids_md = ", ".join(f"`{fid}`" for fid in cleaned_fids)
            parts.append(f"Findings: {fids_md}")
        audit_header_lines.append(f"Source Audit: {' · '.join(parts)}")

    lines: list[str] = [
        *meta_lines,
        "",
        " ".join(header_parts),
        *audit_header_lines,
        "",
        "## Problem / Goal",
        story.problem_goal.strip() or story.title,
        "",
        "## Architecture & Technical Specification",
    ]

    if story.target_modules:
        mods = ", ".join(f"`{m}`" for m in story.target_modules)
        lines.append(f"- **Target Modules:** {mods}")
    if story.reserved_sequence:
        lines.append(f"- **Reserved Sequence / Slot:** `{story.reserved_sequence}`")
    if adr_reference:
        lines.append(f"- **Design ADR Reference:** `{adr_reference}`")
    if story.contract_spec:
        lines.append(f"- **Schema / API / Wire Contract:** {story.contract_spec.strip()}")
    if story.invariants:
        lines.append("- **Concurrency, State & Security Invariants:**")
        lines.extend(f"  - {inv}" for inv in story.invariants)

    lines.extend(["", "## Non-Goals & Frozen Boundaries"])
    if story.non_goals:
        lines.extend(f"- **Out of Scope:** {ng}" for ng in story.non_goals)
    else:
        lines.append("- **Out of Scope:** Unrelated refactoring or sibling story responsibilities.")
    if story.frozen_boundaries:
        frozen_str = ", ".join(f"`{f}`" for f in story.frozen_boundaries)
        lines.append(f"- **Frozen Boundaries (DO NOT MODIFY):** {frozen_str}")

    lines.extend(["", "## Adversarial Edge Cases to Cover"])
    if story.adversarial_edge_cases:
        lines.extend(f"- {case}" for case in story.adversarial_edge_cases)
    else:
        lines.append("- _(None specified yet)_")

    lines.extend(["", "## Acceptance Criteria"])
    if story.acceptance_criteria:
        lines.extend(f"- [ ] {ac}" for ac in story.acceptance_criteria)
    if story.verification_commands:
        joined = " && ".join(story.verification_commands)
        if not any(joined in ac or story.verification_commands[0] in ac for ac in story.acceptance_criteria):
            lines.append(
                f"- [ ] Zero diffs to frozen boundaries; verification passes with 0 warnings: `{joined}`"
            )

    return "\n".join(lines).strip() + "\n"


def render_epic_markdown(
    epic: DraftEpic,
    *,
    story_refs: list[CreatedIssueRef] | None = None,
    stories: list[DraftStory] | None = None,
    adr_pr_url: str = "",
    source_audit_id: str | None = None,
    source_audit_finding_ids: list[str] | None = None,
) -> str:
    """Render the Parent Epic body with live Markdown sub-issue task checklist."""
    lines = ["## Overview", epic.summary.strip() or epic.title]
    cleaned_audit_id = (source_audit_id or "").strip() or None
    cleaned_fids = list(
        dict.fromkeys(fid.strip() for fid in (source_audit_finding_ids or []) if fid and fid.strip())
    )
    if cleaned_audit_id or cleaned_fids:
        parts: list[str] = []
        if cleaned_audit_id:
            parts.append(f"`{cleaned_audit_id}`")
        if cleaned_fids:
            fids_md = ", ".join(f"`{fid}`" for fid in cleaned_fids)
            parts.append(f"Findings: {fids_md}")
        lines.extend(["", f"**Source Audit:** {' · '.join(parts)}"])
    if epic.adr_reference or adr_pr_url:
        adr_link = adr_pr_url or f"`{epic.adr_reference}`"
        lines.extend(["", f"**Design ADR:** {adr_link}"])
    lines.extend(["", "## Implementation Stories"])
    if story_refs:
        for story_ref in story_refs:
            lines.append(f"- [ ] #{story_ref.number} — {story_ref.title}")
    elif stories:
        for st in stories:
            deps = ", ".join(st.depends_on_keys) if st.depends_on_keys else "None"
            lines.append(f"- [ ] `[{st.key}]` {st.title} _(depends on: {deps})_")
    return "\n".join(lines).strip() + "\n"
