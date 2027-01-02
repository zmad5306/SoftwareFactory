"""Refinement Studio orchestration engine: Stages 1-6, surgical story refine, DoR auto-fix, & lessons."""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig, FrontierTier, TargetRepoConfig
from vibefab.frontier import (
    FrontierProviderRegistry,
    FrontierTurnRequest,
    FrontierTurnResult,
    RepoRefinementContext,
    build_repo_refinement_context,
    compose_refinement_prompt,
    default_frontier_registry,
)
from vibefab.frontier.base import extract_json_object_from_text
from vibefab.llm import LiteLLMGateway, LLMGateway
from vibefab.models import PullRequestInfo, RoleName, StatusLabel, TokenUsage
from vibefab.refinement.deterministic import (
    build_deterministic_grounding,
    merge_dor_reports,
    probe_open_pr_collisions,
    probe_sequence_counters,
    repair_draft_deterministically,
    resolve_effective_refinement_depth,
    run_deterministic_dor_checks,
    toposort_draft_stories,
)
from vibefab.refinement.models import (
    ADRAssessment,
    ADRPolicyMode,
    ADRProposal,
    AutoFixPatch,
    CandidateModule,
    DecisionCard,
    DecisionOption,
    DoRAuditReport,
    DoRGateResult,
    DraftEpic,
    DraftStory,
    FrozenBoundaryItem,
    GrillExchange,
    GrillInterviewState,
    GrillTurnResponse,
    GroundingReport,
    LessonHarvestReport,
    OpenPRCollision,
    PublishResult,
    RefinementDepth,
    RefinementDraft,
    RefinementGroundingMode,
    RefinementLesson,
    RefinementMode,
    RefinementPlan,
    RefinementSession,
    RefinementTurnRecord,
    SequenceCounter,
    StoryDoRReport,
)
from vibefab.refinement.publisher import (
    build_finding_issue_map,
    build_publish_plan,
    publish_refinement_session,
)
from vibefab.refinement.store import RefinementStore

logger = logging.getLogger(__name__)

EventCallback = Callable[[dict[str, Any]], None]


def _git_head_sha(repo_path: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return ""


def _add_usage(base: TokenUsage, delta: TokenUsage) -> TokenUsage:
    return TokenUsage(
        prompt_tokens=base.prompt_tokens + delta.prompt_tokens,
        cached_tokens=base.cached_tokens + delta.cached_tokens,
        completion_tokens=base.completion_tokens + delta.completion_tokens,
        estimated_cost_usd=round(base.estimated_cost_usd + delta.estimated_cost_usd, 6),
    )


def _demo_grounding(
    session: RefinementSession,
    repo_context: RepoRefinementContext | None,
    open_prs: list[tuple[PullRequestInfo, list[str]]],
) -> GroundingReport:
    """Rich deterministic Stage 2 grounding fixture for demo/mock mode."""
    stack = repo_context.target_config.stack if repo_context else "python"
    is_rust = stack == "rust" or "veil" in session.repo_full_name.lower()
    agent_files = [a.path for a in repo_context.agent_files] if repo_context else ["AGENTS.md"]
    overlay = repo_context.overlay_skill.path if (repo_context and repo_context.overlay_skill) else None
    verify_cmds = (
        dict(repo_context.target_config.commands.ordered_verification_steps())
        if repo_context
        else {"lint": "ruff check .", "test": "pytest -q"}
    )

    if is_rust:
        return GroundingReport(
            base_sha=session.base_sha or "a8f4c21",
            detected_stack="rust",
            discovered_agent_files=agent_files or ["AGENTS.md"],
            overlay_skill=overlay,
            factory_yml_found=True,
            candidate_modules=[
                CandidateModule(path="crates/veil-crypto/src/lib.rs", role="Core cryptographic envelope & transcript types", pattern_notes="ZeroizeOnDrop + redacted Debug"),
                CandidateModule(path="crates/veil-server/src/http.rs", role="Central HTTP router & epoch endpoints", pattern_notes="Axum Router with AppState"),
                CandidateModule(path="crates/veil-client/src/upload.rs", role="Client upload & staged blob recovery", pattern_notes="0600 O_NOFOLLOW staging"),
                CandidateModule(path="crates/veil-desktop/src/ipc.rs", role="Desktop Tauri IPC boundary", pattern_notes="Narrow command handlers"),
            ],
            sequence_counters=[
                SequenceCounter(name="sql_migrations", current_max="0014", next_available="0015", location="crates/veil-server/migrations/"),
            ],
            open_pr_collisions=[
                OpenPRCollision(
                    pr_number=142,
                    issue_number=138,
                    pr_title="[Factory #138] Add audit log index migration 0014",
                    severity="direct",
                    overlapping_paths=["crates/veil-server/migrations/0014_audit_idx.sql"],
                    recommendation="Touches EMBEDDED_MIGRATIONS (0014). Reserve migration 0015 and sequence Server story after #138.",
                    pinned_dependency=True,
                ),
                OpenPRCollision(
                    pr_number=145,
                    issue_number=140,
                    pr_title="[Factory #140] Add workspace export health route",
                    severity="soft",
                    overlapping_paths=["crates/veil-server/src/http.rs", "crates/veil-server/openapi.json"],
                    recommendation="Shared router & OpenAPI route count; note rebase point in Server story.",
                    pinned_dependency=False,
                ),
            ],
            frozen_boundaries=[
                FrozenBoundaryItem(path="scripts/audit-unsafe.sh", source=".factory.yml", reason="Fail-closed unsafe audit gate"),
                FrozenBoundaryItem(path="deny.toml", source=".factory.yml", reason="Dependency & advisory policy"),
                FrozenBoundaryItem(path="crates/veil-sandbox/**", source=".factory.yml", reason="Unrelated isolation crate"),
            ],
            verification_commands=verify_cmds or {
                "lint": "cargo fmt --all -- --check && cargo clippy --workspace --all-targets -- -D warnings && bash scripts/audit-unsafe.sh",
                "test": "cargo test --workspace",
            },
            adr_assessment=ADRAssessment(
                recommended=True,
                reasons=["Spans 4 crates", "Touches cryptographic trust boundary & sequential migration 0015"],
                suggested_adr_path="docs/adr/ADR-0019-scoped-initiative.md",
            ),
            summary="Grounded against Rust workspace; detected migration 0014 in PR #142, 3 frozen boundaries, and cross-crate ADR trigger.",
        )

    collisions: list[OpenPRCollision] = []
    for pr, files in open_prs[:3]:
        collisions.append(
            OpenPRCollision(
                pr_number=pr.number,
                issue_number=3 if pr.number == 101 else None,
                pr_title=pr.title,
                severity="soft" if pr.number == 101 else "clear",
                overlapping_paths=files or ["src/auth/middleware.py"],
                recommendation="Touches shared auth middleware; coordinate rebase if modifying request auth context."
                if pr.number == 101
                else "Disjoint modules — safe to execute in parallel.",
                pinned_dependency=False,
            )
        )
    if not collisions:
        collisions.append(
            OpenPRCollision(
                pr_number=101,
                issue_number=3,
                pr_title="[Factory #3] Add JWT bearer authentication middleware",
                severity="soft",
                overlapping_paths=["src/auth/middleware.py"],
                recommendation="Shared middleware layer; note rebase checkpoint in API story.",
                pinned_dependency=False,
            )
        )

    return GroundingReport(
        base_sha=session.base_sha or "4d91e0b",
        detected_stack=stack,
        discovered_agent_files=agent_files,
        overlay_skill=overlay,
        factory_yml_found=bool(repo_context and repo_context.target_config.source.startswith(".factory")),
        candidate_modules=[
            CandidateModule(path="src/gateway/models.py", role="Core Pydantic domain contracts", pattern_notes="Frozen dataclasses & Pydantic v2"),
            CandidateModule(path="src/gateway/routes.py", role="FastAPI HTTP router", pattern_notes="Dependency-injected handlers"),
            CandidateModule(path="tests/test_gateway.py", role="Pytest integration suite", pattern_notes="TestClient fixtures"),
        ],
        sequence_counters=[
            SequenceCounter(name="migrations", current_max="0012", next_available="0013", location="migrations/"),
        ],
        open_pr_collisions=collisions,
        frozen_boundaries=[
            FrozenBoundaryItem(path=".github/workflows/**", source=".factory.yml", reason="CI/CD pipelines"),
            FrozenBoundaryItem(path="src/auth/**", source=".factory.yml", reason="Authentication trust boundary"),
        ],
        verification_commands=verify_cmds or {"lint": "ruff check .", "typecheck": "mypy src", "test": "pytest -q"},
        adr_assessment=ADRAssessment(
            recommended=session.adr_policy == "adr_pr_first" or "architecture" in session.raw_input.lower() or "protocol" in session.raw_input.lower(),
            reasons=["Multi-layer API + persistence contract"],
            suggested_adr_path="docs/adr/ADR-0010-design.md",
        ),
        summary=f"Grounded `{session.title}` on `{session.repo_full_name}` ({stack}); scanned {len(collisions)} open PR(s) and verified frozen boundaries.",
    )


def _demo_refinement(session: RefinementSession) -> RefinementPlan:
    adr_req = bool(
        session.adr_policy == "adr_pr_first"
        or (session.adr_policy == "auto" and session.grounding and session.grounding.adr_assessment.recommended)
    )
    adr_path = (
        session.grounding.adr_assessment.suggested_adr_path
        if (session.grounding and session.grounding.adr_assessment.suggested_adr_path)
        else "docs/adr/ADR-0019-design.md"
    )
    return RefinementPlan(
        needs_human_input=True,
        decision_cards=[
            DecisionCard(
                id="conflict-semantics",
                title="Conflict & Transient Failure Semantics",
                category="API & Fail-Closed Contract",
                question="When a concurrent conflict or stale state version occurs during write/commit, how should the server and client respond?",
                why_it_matters="Pins exact HTTP status code, machine-readable error code, and whether staged work is preserved on transient errors.",
                selected_option_id="fail-closed-409",
                options=[
                    DecisionOption(
                        id="fail-closed-409",
                        label="Return HTTP 409 CONFLICT_STALE_STATE; preserve staged state on 408/429/5xx, roll back only on definitive 4xx",
                        pros=["Fail-closed before mutation", "Zero data loss on transient retries", "Deterministic client recovery"],
                        cons=["Requires bounded retry cap (max 2) and TTL cleanup"],
                        recommended=True,
                    ),
                    DecisionOption(
                        id="purge-immediately",
                        label="Return HTTP 409 and immediately discard staged state",
                        pros=["Simpler server cleanup"],
                        cons=["Forces full caller retry from scratch on concurrent races"],
                        recommended=False,
                    ),
                ],
            ),
            DecisionCard(
                id="concurrency-locking",
                title="Concurrency & Lock Ordering Strategy",
                category="Concurrency & State",
                question="How should concurrent state transitions guarantee deterministic winners with zero deadlocks?",
                why_it_matters="Prevents TOCTOU races and database deadlocks under parallel factory or user requests.",
                selected_option_id="deterministic-cas",
                options=[
                    DecisionOption(
                        id="deterministic-cas",
                        label="Explicit parent-before-child lock order + version CAS guard; zero external I/O inside transactions",
                        pros=["Deadlock-free total order", "Short transaction hold time"],
                        cons=["Requires explicit transaction helper"],
                        recommended=True,
                    ),
                    DecisionOption(
                        id="optimistic-retry",
                        label="Serializable isolation with unbounded retry loop",
                        pros=["Less boilerplate"],
                        cons=["Risk of retry storms under contention"],
                        recommended=False,
                    ),
                ],
            ),
        ],
        inline_technical_decisions=[
            "Every write path fails closed on malformed, oversized, or stale-version inputs before mutating state.",
            "No secrets or raw tokens appear in logs, error responses, or Debug representations.",
        ],
        adr_proposal=ADRProposal(
            required=adr_req,
            path=adr_path,
            title=f"ADR: {session.title}",
            markdown=(
                f"# ADR: {session.title}\n\n"
                "## Status\nProposed (Design-Only ADR)\n\n"
                "## Locked Contracts\n"
                "- **Conflict Response:** `HTTP 409` with `{ \"code\": \"CONFLICT_STALE_STATE\", \"current_version\": <int> }`.\n"
                "- **Retry & Rollback:** Preserve staged payload on `408`/`429`/`5xx`; roll back deterministically on definitive `4xx`.\n"
                "- **Lock Order:** Lock parent resource row before child state rows; zero network I/O inside DB transactions.\n"
                "- **Migration Reservation:** Reserve next contiguous sequence slot before implementation stories execute.\n"
            )
            if adr_req
            else "",
        ),
    )


def _preselect_card_default(card: DecisionCard | None) -> None:
    if card is None:
        return
    if not card.selected_option_id and card.options:
        rec = next((o for o in card.options if o.recommended), card.options[0])
        card.selected_option_id = rec.id


def _format_answer_summary(card: DecisionCard) -> str:
    opt_label = ""
    if card.selected_option_id:
        match = next((o for o in card.options if o.id == card.selected_option_id), None)
        opt_label = match.label if match else card.selected_option_id
    custom = card.custom_answer.strip()
    if opt_label and custom:
        return f"{opt_label} — Custom note: {custom}"
    if custom:
        return custom
    return opt_label or "(accepted default)"


def _merge_unique_str(existing: list[str], incoming: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in [*existing, *incoming]:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


_RESTRUCTURE_GATE_IDS: frozenset[int] = frozenset({1, 2})


def _preserve_story_metadata(
    orig: DraftStory,
    patched: DraftStory,
    *,
    failing_gate_ids: set[int],
) -> DraftStory:
    """Restore non-empty baseline metadata accidentally dropped by an LLM patch."""
    out = patched.model_copy(deep=True)
    if not out.title.strip() and orig.title.strip():
        out.title = orig.title
    if not out.problem_goal.strip() and orig.problem_goal.strip():
        out.problem_goal = orig.problem_goal
    if not out.target_modules and orig.target_modules:
        out.target_modules = list(orig.target_modules)
    if not out.contract_spec.strip() and orig.contract_spec.strip():
        out.contract_spec = orig.contract_spec
    if not out.invariants and orig.invariants:
        out.invariants = list(orig.invariants)
    if not out.non_goals and orig.non_goals:
        out.non_goals = list(orig.non_goals)
    if not out.frozen_boundaries and orig.frozen_boundaries:
        out.frozen_boundaries = list(orig.frozen_boundaries)
    if not out.adversarial_edge_cases and orig.adversarial_edge_cases:
        out.adversarial_edge_cases = list(orig.adversarial_edge_cases)
    if not out.acceptance_criteria and orig.acceptance_criteria:
        out.acceptance_criteria = list(orig.acceptance_criteria)
    if not out.verification_commands and orig.verification_commands:
        out.verification_commands = list(orig.verification_commands)
    if not out.labels and orig.labels:
        out.labels = list(orig.labels)
    if not out.estimated_scope.strip() and orig.estimated_scope.strip():
        out.estimated_scope = orig.estimated_scope
    if not out.depends_on_keys and orig.depends_on_keys and not (_RESTRUCTURE_GATE_IDS & failing_gate_ids):
        out.depends_on_keys = list(orig.depends_on_keys)
    if not out.depends_on_issues and orig.depends_on_issues and 8 not in failing_gate_ids:
        out.depends_on_issues = list(orig.depends_on_issues)
    if (
        not out.reserved_sequence.strip()
        and orig.reserved_sequence.strip()
        and not ({2, 8} & failing_gate_ids)
    ):
        out.reserved_sequence = orig.reserved_sequence
    if out.merge_model is None and orig.merge_model is not None:
        out.merge_model = orig.merge_model
    if out.merge_effort is None and orig.merge_effort is not None:
        out.merge_effort = orig.merge_effort
    return out


def _preserve_epic_metadata(
    orig: DraftEpic,
    candidate: DraftEpic | None,
    *,
    epic_sanitization_failed: bool = False,
) -> DraftEpic:
    """Preserve baseline Epic metadata when an LLM patch omits or blanks it."""
    if candidate is None:
        return orig.model_copy(deep=True)
    out = candidate.model_copy(deep=True)
    if orig.create_epic:
        if not out.create_epic and not out.title.strip():
            return orig.model_copy(deep=True)
        if not out.title.strip() and orig.title.strip():
            out.title = orig.title
        if not out.summary.strip() and orig.summary.strip() and not epic_sanitization_failed:
            out.summary = orig.summary
        if not out.milestone.strip() and orig.milestone.strip():
            out.milestone = orig.milestone
        if not out.adr_reference.strip() and orig.adr_reference.strip():
            out.adr_reference = orig.adr_reference
        if not out.labels and orig.labels:
            out.labels = list(orig.labels)
    return out


def _preserve_draft_metadata(
    original: RefinementDraft,
    candidate: RefinementDraft,
    *,
    grounding: GroundingReport | None = None,
    failing_gates_by_key: dict[str, set[int]] | None = None,
    epic_sanitization_failed: bool = False,
) -> RefinementDraft:
    """Preserve Epic and per-story baseline metadata across restructure/split updates."""
    orig_by_key = {st.key: st for st in original.stories}
    fallback_frozen = (
        [f.path for f in grounding.frozen_boundaries]
        if (grounding and grounding.frozen_boundaries)
        else next((list(st.frozen_boundaries) for st in original.stories if st.frozen_boundaries), [])
    )
    fallback_verify = (
        list(grounding.verification_commands.values())
        if (grounding and grounding.verification_commands)
        else next(
            (list(st.verification_commands) for st in original.stories if st.verification_commands),
            [],
        )
    )
    gates_map = failing_gates_by_key or {}
    rebuilt_stories: list[DraftStory] = []
    for st in candidate.stories:
        orig = orig_by_key.get(st.key)
        if orig is not None:
            rebuilt_stories.append(
                _preserve_story_metadata(
                    orig,
                    st,
                    failing_gate_ids=gates_map.get(st.key, set()),
                )
            )
        else:
            copied = st.model_copy(deep=True)
            if not copied.frozen_boundaries and fallback_frozen:
                copied.frozen_boundaries = list(fallback_frozen)
            if not copied.verification_commands and fallback_verify:
                copied.verification_commands = list(fallback_verify)
            if not copied.labels:
                copied.labels = ["story"]
            rebuilt_stories.append(copied)

    return RefinementDraft(
        epic=_preserve_epic_metadata(
            original.epic,
            candidate.epic,
            epic_sanitization_failed=epic_sanitization_failed,
        ),
        stories=rebuilt_stories,
        rationale=candidate.rationale.strip() or original.rationale,
    )


def _detect_deterministic_regressions(
    pre_det: DoRAuditReport,
    post_det: DoRAuditReport,
    *,
    protected_keys: set[str],
) -> tuple[list[tuple[str, int, str]], list[tuple[str, int, str]]]:
    """Compare pre/post deterministic DoR checks and return (protected_regressions, other_regressions)."""
    pre_map: dict[str, dict[int, DoRGateResult]] = {
        sr.story_key: {g.gate_id: g for g in sr.gates} for sr in pre_det.stories
    }
    post_map: dict[str, dict[int, DoRGateResult]] = {
        sr.story_key: {g.gate_id: g for g in sr.gates} for sr in post_det.stories
    }
    protected_regs: list[tuple[str, int, str]] = []
    other_regs: list[tuple[str, int, str]] = []
    for key, post_gates in post_map.items():
        pre_gates = pre_map.get(key)
        if pre_gates is None:
            continue
        for gate_id, post_g in post_gates.items():
            pre_g = pre_gates.get(gate_id)
            if pre_g is not None and pre_g.status != "fail" and post_g.status == "fail":
                entry = (key, gate_id, post_g.evidence or "deterministic gate regressed to fail")
                if key in protected_keys:
                    protected_regs.append(entry)
                else:
                    other_regs.append(entry)
    return protected_regs, other_regs


def _format_readonly_stories_summary(stories: list[DraftStory]) -> str:
    """Compact read-only context summary of sibling/passing stories for DAG & scope awareness."""
    summary = [
        {
            "key": st.key,
            "title": st.title,
            "wave": st.wave,
            "depends_on_keys": st.depends_on_keys,
            "depends_on_issues": st.depends_on_issues,
            "reserved_sequence": st.reserved_sequence,
            "target_modules": st.target_modules,
        }
        for st in stories
    ]
    return f"```json\n{json.dumps(summary, indent=2)}\n```"


def _build_grill_task_body(
    session: RefinementSession,
    exchanges: list[GrillExchange],
    resolved_branches: list[str],
    remaining_branches: list[str],
    *,
    follow_up_topic: str = "",
) -> str:
    parts: list[str] = [
        "## Brand-New Feature To Grill (`vibefab-grill-me`)",
        f"- **Title:** {session.title}",
        f"- **Mode:** `{session.mode}`",
        f"- **ADR Policy:** `{session.adr_policy}`",
        "",
        "### Raw Feature Idea & Requirements",
        session.raw_input or "(none)",
        "",
        "### Stage 2 Grounding Report",
        f"```json\n{json.dumps(session.grounding.model_dump() if session.grounding else {}, indent=2)}\n```",
    ]
    if exchanges:
        transcript = [
            {
                "turn": ex.turn,
                "branch": ex.branch,
                "question_id": ex.question.id,
                "question": ex.question.question,
                "locked_answer": ex.answer_summary,
                "selected_option_id": ex.question.selected_option_id,
                "custom_answer": ex.question.custom_answer,
            }
            for ex in exchanges
        ]
        parts.extend(
            [
                "",
                f"### Interview Transcript So Far ({len(exchanges)} Answered Question(s))",
                f"- **Resolved Branches:** {json.dumps(resolved_branches)}",
                f"- **Remaining Branches:** {json.dumps(remaining_branches)}",
                f"```json\n{json.dumps(transcript, indent=2)}\n```",
            ]
        )
    if follow_up_topic.strip():
        parts.extend(
            [
                "",
                "### User Follow-Up Probe",
                f"The user asked to continue grilling on this specific angle before slicing: {follow_up_topic.strip()}",
            ]
        )
    parts.extend(
        [
            "",
            "### Your Turn Instructions",
            "- First inspect the repository if any open question can be answered from code; report verified facts in `codebase_context` rather than asking the user.",
            "- Ask **exactly ONE** highest-leverage unresolved question (`current_question`) whose prerequisites are settled, with 2–4 concrete options and your recommended answer marked `recommended: true`.",
            "- Do NOT repeat any question already answered in the transcript above.",
            "- Only set `interview_complete: true` (and `current_question: null`) once every branch of the design tree is settled and you have written a concrete `shared_understanding_summary`, `inline_technical_decisions`, and (if triggered) `adr_proposal`.",
        ]
    )
    return "\n".join(parts)


def _demo_grill_turn(
    session: RefinementSession,
    turn: int,
    exchanges: list[GrillExchange],
    *,
    follow_up_topic: str = "",
) -> GrillTurnResponse:
    """Deterministic multi-turn Grill Me fixture for demo/mock mode."""
    adr_req = bool(
        session.adr_policy == "adr_pr_first"
        or (
            session.adr_policy == "auto"
            and session.grounding
            and session.grounding.adr_assessment.recommended
        )
    )
    adr_path = (
        session.grounding.adr_assessment.suggested_adr_path
        if (session.grounding and session.grounding.adr_assessment.suggested_adr_path)
        else "docs/adr/ADR-0019-design.md"
    )
    modules_str = (
        ", ".join(m.path for m in session.grounding.candidate_modules[:3])
        if (session.grounding and session.grounding.candidate_modules)
        else "core modules"
    )

    if follow_up_topic.strip():
        card = DecisionCard(
            id=f"grill-followup-{turn}",
            title="Follow-Up Design Probe",
            category="Follow-Up Probe",
            question=f"Regarding \"{follow_up_topic.strip()}\", how strictly should we bound its behavior in v1?",
            why_it_matters="Keeps the first shipped increment tight while locking exact acceptance criteria for the follow-up concern.",
            options=[
                DecisionOption(
                    id="scoped-v1-strict",
                    label="Enforce strict fail-closed validation in v1 and defer optional enhancements to a follow-up story",
                    pros=["Keeps PR scope under 400 LOC", "Fail-closed security/correctness from day 1"],
                    cons=["Deferring secondary ergonomics to a follow-up"],
                    recommended=True,
                ),
                DecisionOption(
                    id="full-scope-now",
                    label="Include full end-to-end configurability inside this Epic",
                    pros=["Complete capability in one Epic"],
                    cons=["Adds extra stories and surface area to test"],
                    recommended=False,
                ),
            ],
        )
        _preselect_card_default(card)
        return GrillTurnResponse(
            interview_complete=False,
            current_branch="Follow-Up Probe",
            codebase_context=f"Checked {modules_str} for existing hooks related to your follow-up topic.",
            current_question=card,
            resolved_branches=[ex.branch for ex in exchanges if ex.branch],
            remaining_branches=[],
        )

    if turn <= 1:
        card = DecisionCard(
            id="grill-scope-workflow",
            title="Feature Trigger & Scope Boundary",
            category="Scope & User Workflow",
            question=f"For '{session.title}', should this capability activate automatically by default or require explicit opt-in per workflow?",
            why_it_matters="Determines backwards compatibility, rollout risk, and whether existing callers need migration guards.",
            options=[
                DecisionOption(
                    id="default-enabled-with-optout",
                    label="Enable by default for new workflows with an explicit opt-out flag for legacy callers",
                    pros=["Immediate value on new features", "Safe escape hatch for edge cases"],
                    cons=["Requires documenting the default behavior clearly"],
                    recommended=True,
                ),
                DecisionOption(
                    id="explicit-opt-in",
                    label="Keep strictly opt-in behind a feature flag until manually enabled",
                    pros=["Zero behavior change for existing flows"],
                    cons=["Extra friction for users adopting the new feature"],
                    recommended=False,
                ),
            ],
        )
        _preselect_card_default(card)
        return GrillTurnResponse(
            interview_complete=False,
            current_branch="Scope & User Workflow",
            codebase_context=f"Verified live repo layout ({modules_str}) and frozen boundaries so we only ask product/design forks the code cannot answer.",
            current_question=card,
            resolved_branches=[],
            remaining_branches=["Conflict & Failure Semantics", "Concurrency & Lock Ordering"],
            inline_technical_decisions=[
                "No secrets or raw tokens appear in logs, error responses, or Debug representations.",
            ],
        )

    if turn == 2:
        card = DecisionCard(
            id="conflict-semantics",
            title="Conflict & Transient Failure Semantics",
            category="Conflict & Failure Semantics",
            question="When a concurrent conflict or stale state version occurs during write/commit, how should the server and client respond?",
            why_it_matters="Pins exact HTTP status code, machine-readable error code, and whether staged work is preserved on transient errors.",
            options=[
                DecisionOption(
                    id="fail-closed-409",
                    label="Return HTTP 409 CONFLICT_STALE_STATE; preserve staged state on 408/429/5xx, roll back only on definitive 4xx",
                    pros=["Fail-closed before mutation", "Zero data loss on transient retries", "Deterministic client recovery"],
                    cons=["Requires bounded retry cap (max 2) and TTL cleanup"],
                    recommended=True,
                ),
                DecisionOption(
                    id="purge-immediately",
                    label="Return HTTP 409 and immediately discard staged state",
                    pros=["Simpler server cleanup"],
                    cons=["Forces full caller retry from scratch on concurrent races"],
                    recommended=False,
                ),
            ],
        )
        _preselect_card_default(card)
        return GrillTurnResponse(
            interview_complete=False,
            current_branch="Conflict & Failure Semantics",
            codebase_context="Inspected error handling conventions in the target modules; HTTP/error code semantics remain an explicit product/API fork.",
            current_question=card,
            resolved_branches=["Scope & User Workflow"],
            remaining_branches=["Concurrency & Lock Ordering"],
            inline_technical_decisions=[
                "Every write path fails closed on malformed, oversized, or stale-version inputs before mutating state.",
            ],
        )

    if turn == 3:
        card = DecisionCard(
            id="concurrency-locking",
            title="Concurrency & Lock Ordering Strategy",
            category="Concurrency & Lock Ordering",
            question="How should concurrent state transitions guarantee deterministic winners with zero deadlocks?",
            why_it_matters="Prevents TOCTOU races and database deadlocks under parallel factory or user requests.",
            options=[
                DecisionOption(
                    id="deterministic-cas",
                    label="Explicit parent-before-child lock order + version CAS guard; zero external I/O inside transactions",
                    pros=["Deadlock-free total order", "Short transaction hold time"],
                    cons=["Requires explicit transaction helper"],
                    recommended=True,
                ),
                DecisionOption(
                    id="optimistic-retry",
                    label="Serializable isolation with unbounded retry loop",
                    pros=["Less boilerplate"],
                    cons=["Risk of retry storms under contention"],
                    recommended=False,
                ),
            ],
        )
        _preselect_card_default(card)
        return GrillTurnResponse(
            interview_complete=False,
            current_branch="Concurrency & Lock Ordering",
            codebase_context="Checked persistence & transaction helpers; final branch is locking and contention behavior.",
            current_question=card,
            resolved_branches=["Scope & User Workflow", "Conflict & Failure Semantics"],
            remaining_branches=[],
        )

    locked_bullets = "\n".join(
        f"- **{ex.branch or ex.question.title}:** {ex.answer_summary}" for ex in exchanges
    )
    summary = (
        f"Shared understanding reached for **{session.title}** after {len(exchanges)} design-tree decision(s):\n"
        f"{locked_bullets or '- All core contracts aligned with repository conventions.'}"
    )
    return GrillTurnResponse(
        interview_complete=True,
        current_branch="",
        codebase_context="",
        current_question=None,
        resolved_branches=[
            "Scope & User Workflow",
            "Conflict & Failure Semantics",
            "Concurrency & Lock Ordering",
        ],
        remaining_branches=[],
        shared_understanding_summary=summary,
        inline_technical_decisions=[
            "Every write path fails closed on malformed, oversized, or stale-version inputs before mutating state.",
            "No secrets or raw tokens appear in logs, error responses, or Debug representations.",
        ],
        adr_proposal=ADRProposal(
            required=adr_req,
            path=adr_path,
            title=f"ADR: {session.title}",
            markdown=(
                f"# ADR: {session.title}\n\n"
                "## Status\nProposed (Design-Only ADR)\n\n"
                "## Locked Contracts (from Grill Me Interview)\n"
                f"{locked_bullets}\n"
                "- **Conflict Response:** `HTTP 409` with `{ \"code\": \"CONFLICT_STALE_STATE\", \"current_version\": <int> }`.\n"
                "- **Lock Order:** Lock parent resource row before child state rows; zero network I/O inside DB transactions.\n"
            )
            if adr_req
            else "",
        ),
    )


def _demo_draft(session: RefinementSession) -> RefinementDraft:
    g = session.grounding
    is_rust = bool(g and g.detected_stack == "rust")
    frozen = [f.path for f in g.frozen_boundaries] if g and g.frozen_boundaries else [".github/workflows/**"]
    verify_cmds = list(g.verification_commands.values()) if (g and g.verification_commands) else ["ruff check .", "pytest -q"]
    pinned_ext = [
        c.issue_number
        for c in (g.open_pr_collisions if g else [])
        if c.pinned_dependency and c.issue_number is not None
    ]
    base_title = session.title.strip() or "New Initiative"
    seq_next = g.sequence_counters[0].next_available if (g and g.sequence_counters) else "0015"
    adr_ref = (
        session.refinement.adr_proposal.path
        if (session.refinement and session.refinement.adr_proposal.required)
        else ""
    )

    if is_rust:
        stories = [
            DraftStory(
                key="S1",
                title=f"[Story] Core Contracts & Zeroizing Envelope Types for {base_title}",
                layer="Core / Crypto",
                wave=1,
                parallel_lane="Foundation",
                depends_on_keys=[],
                reserved_sequence="Contract v2",
                priority="P0",
                labels=["story", "phase-2", "area:crypto"],
                merge_effort="xhigh",
                estimated_scope="~220 LOC · 3 files",
                problem_goal=f"Define canonical binary transcript and zeroizing envelope types for {base_title} so server and client share one tamper-evident contract.",
                target_modules=["crates/veil-crypto/src/lib.rs", "crates/veil-crypto/src/envelope.rs"],
                contract_spec="Canonical little-endian transcript with magic header, u16 version, u64 epoch, and digest; ZeroizeOnDrop + redacted Debug.",
                invariants=["Zero .await while unwrapped keys are live", "Redacted Debug prints '[REDACTED]'", "Fail closed before decryption on version/epoch mismatch"],
                non_goals=["HTTP endpoints or migrations (S2)", "Client retry loop (S3)"],
                frozen_boundaries=frozen,
                adversarial_edge_cases=[
                    "Replay / downgrade attempt (epoch N-1 against expected N) -> fails closed with CryptoError::EpochDowngrade before decryption",
                    "Tampered header byte in canonical transcript -> AEAD verification fails deterministically",
                    "0-length or >64KB malformed payload -> rejected with CryptoError::MalformedEnvelope without panic",
                ],
                acceptance_criteria=[
                    "Canonical transcript encode/decode roundtrips cleanly in crates/veil-crypto unit tests",
                    "Dedicated negative unit tests verify downgrade, tamper, boundary size, and redacted Debug invariants",
                    f"Zero diffs to frozen boundaries; {' && '.join(verify_cmds)} pass with 0 warnings",
                ],
                verification_commands=verify_cmds,
            ),
            DraftStory(
                key="S2",
                title=f"[Story] Server Migration {seq_next}, Atomic State Endpoint & 409 Conflict Contract",
                layer="Server / DB",
                wave=2,
                parallel_lane="Lane A (Backend)",
                depends_on_keys=["S1"],
                depends_on_issues=pinned_ext,
                reserved_sequence=f"mig {seq_next}",
                priority="P1",
                labels=["story", "phase-2", "area:server"],
                merge_effort="high",
                estimated_scope="~300 LOC · 4 files",
                problem_goal=f"Add SQL migration {seq_next}, enforce deadlock-free lock ordering, and expose atomic endpoint returning 409 CONFLICT_STALE_STATE on races.",
                target_modules=[f"crates/veil-server/migrations/{seq_next}_state.sql", "crates/veil-server/src/http.rs", "crates/veil-server/openapi.json"],
                contract_spec="POST /v1/state/rotate -> 201 {version, updated_at}; stale commit -> 409 {code: 'CONFLICT_STALE_STATE', current_version}.",
                invariants=["Lock parent row FOR UPDATE before child rows", "Zero network I/O inside DB transactions", "Update OpenAPI route parity test"],
                non_goals=["Client retry orchestration (S3)", "Desktop settings UI (S4)"],
                frozen_boundaries=frozen,
                adversarial_edge_cases=[
                    "Concurrent dual requests on same workspace -> single CAS winner (201), loser gets deterministic 409, zero deadlocks",
                    "Stale version write attempt -> returns 409 CONFLICT_STALE_STATE with zero partial mutation",
                    "Unauthorized non-admin caller -> fails closed with 403 FORBIDDEN",
                ],
                acceptance_criteria=[
                    f"Migration {seq_next} applies cleanly and server integration tests verify 201/409/403 behavior",
                    "Concurrent race test confirms deterministic CAS winner and zero SQL deadlocks",
                    f"OpenAPI parity + {' && '.join(verify_cmds)} pass with 0 warnings",
                ],
                verification_commands=verify_cmds,
            ),
            DraftStory(
                key="S3",
                title=f"[Story] Client Recovery Engine & Staged Payload Preservation for {base_title}",
                layer="Client / CLI",
                wave=3,
                parallel_lane="Lane A (Client)",
                depends_on_keys=["S2"],
                reserved_sequence="0600 O_NOFOLLOW",
                priority="P1",
                labels=["story", "phase-2", "area:client"],
                merge_effort="high",
                estimated_scope="~260 LOC · 3 files",
                problem_goal="Handle 409 CONFLICT_STALE_STATE cleanly with bounded re-wrap retries while preserving 0600 O_NOFOLLOW staged payloads on transient network errors.",
                target_modules=["crates/veil-client/src/upload.rs", "crates/veil-client/tests/recovery.rs"],
                contract_spec="Catch 409 CONFLICT_STALE_STATE -> refresh version -> retry max 2 times; preserve staged file on 408/429/5xx; rollback only on definitive 4xx.",
                invariants=["Staged files created 0600 with O_NOFOLLOW", "Zero .await while unwrapped secret is live", "Bounded retry cap (max 2)"],
                non_goals=["Server endpoints (S2)", "Desktop UI (S4)"],
                frozen_boundaries=frozen,
                adversarial_edge_cases=[
                    "Mid-operation cancellation / drop -> deterministic resource & secret cleanup",
                    "Symlinked staging path -> rejected fail-closed via O_NOFOLLOW",
                ],
                acceptance_criteria=[
                    "Client recovers from 409 CONFLICT_STALE_STATE and works well under retries",
                ],
                verification_commands=verify_cmds,
            ),
        ]
    else:
        stories = [
            DraftStory(
                key="S1",
                title=f"[Story] Core Schema, Migration {seq_next} & Persistence Contract for {base_title}",
                layer="Core / Storage",
                wave=1,
                parallel_lane="Foundation",
                depends_on_keys=[],
                reserved_sequence=f"mig {seq_next}",
                priority="P0",
                labels=["story", "area:storage"],
                estimated_scope="~210 LOC · 3 files",
                problem_goal=f"Introduce versioned schema migration {seq_next} and transactional repository helpers for {base_title}.",
                target_modules=[f"migrations/{seq_next}_init.sql", "src/gateway/models.py", "tests/test_models.py"],
                contract_spec="Unique idempotency constraint + optimistic version column; atomic parent-before-child lock order.",
                invariants=["Idempotent inserts ignore duplicate keys deterministically", "Zero network I/O inside DB transactions"],
                non_goals=["HTTP route handlers (S2)", "Background retry worker (S3)"],
                frozen_boundaries=frozen,
                adversarial_edge_cases=[
                    "Duplicate idempotency key insert -> returns existing record cleanly without IntegrityError",
                    "Concurrent version CAS conflict -> deterministic winner, StaleStateError for loser, zero deadlocks",
                    "Oversized or empty payload boundary -> rejected with ValidationError before DB write",
                ],
                acceptance_criteria=[
                    f"Migration {seq_next} upgrades/downgrades cleanly and unit tests verify CRUD + version CAS",
                    "Dedicated negative tests cover duplicate key, concurrent CAS conflict, and boundary inputs",
                    f"Zero diffs to frozen boundaries; {' && '.join(verify_cmds)} pass",
                ],
                verification_commands=verify_cmds,
            ),
            DraftStory(
                key="S2",
                title=f"[Story] HTTP API Endpoints & 409 Stale-State Contract for {base_title}",
                layer="API / Server",
                wave=2,
                parallel_lane="Lane A (API)",
                depends_on_keys=["S1"],
                depends_on_issues=pinned_ext,
                reserved_sequence="v1 API",
                priority="P1",
                labels=["story", "area:api"],
                estimated_scope="~250 LOC · 3 files",
                problem_goal=f"Expose validated REST endpoints for {base_title} returning structured 409 CONFLICT_STALE_STATE and 403 error envelopes.",
                target_modules=["src/gateway/routes.py", "tests/test_gateway.py"],
                contract_spec="POST /v1/items -> 201; stale version -> 409 {code: 'CONFLICT_STALE_STATE', current_version}; unauthorized -> 403.",
                invariants=["Validate caller permissions before loading or mutating state", "Verify response schemas explicitly in integration tests"],
                non_goals=["Frontend UI or CLI commands", "Modifying auth middleware"],
                frozen_boundaries=frozen,
                adversarial_edge_cases=[
                    "Unauthenticated or unauthorized caller -> fails closed with HTTP 401/403 before DB mutation",
                    "Stale version header/body -> returns 409 CONFLICT_STALE_STATE without mutating state",
                ],
                acceptance_criteria=[
                    "API routes handle happy path and works well under concurrent clients",
                ],
                verification_commands=verify_cmds,
            ),
        ]

    ordered, _ = toposort_draft_stories(stories)
    return RefinementDraft(
        epic=DraftEpic(
            create_epic=True,
            title=f"[Epic] {base_title}",
            summary=session.raw_input.strip() or f"Autonomous execution-ready Epic for {base_title}.",
            milestone="Next Milestone",
            labels=["epic"],
            adr_reference=adr_ref,
        ),
        stories=ordered,
        rationale="Sliced bottom-up so every Story ships one green, independently testable PR with explicit frozen boundaries and adversarial edge cases.",
    )


class RefinementEngine:
    """Executes the 6-stage Refinement Studio workflow + Continuous Lesson Harvester."""

    def __init__(
        self,
        *,
        config: FactoryConfig,
        store: RefinementStore,
        github_provider: Callable[[], Any],
        repo_path_resolver: Callable[[str], Path | None] | None = None,
        audit_store: AuditStore | None = None,
        registry: FrontierProviderRegistry | None = None,
        local_gateway: LLMGateway | None = None,
        on_system_audit_updated: Callable[[Any], None] | None = None,
        demo_mode: bool = False,
    ) -> None:
        self.config = config
        self.store = store
        self._github_provider = github_provider
        self._repo_path_resolver = repo_path_resolver
        self.audit_store = audit_store
        self.registry = registry or default_frontier_registry
        self._local_gateway = local_gateway
        self._on_system_audit_updated = on_system_audit_updated
        self.demo_mode = demo_mode
        self._cancel_events: dict[str, threading.Event] = {}
        self._lock = threading.RLock()

    def _resolve_repo_path(self, repo_full_name: str) -> Path | None:
        if self._repo_path_resolver is not None:
            resolved = self._repo_path_resolver(repo_full_name)
            if resolved is not None and resolved.is_dir():
                return resolved
        return None

    def _effective_provider_name(self, requested: str | None = None) -> str:
        if self.demo_mode:
            return "mock"
        return (requested or self.config.refinement.provider or "antigravity").strip().lower()

    def inspect_repo_context(self, repo_full_name: str | None = None) -> dict[str, Any]:
        """Fast Stage 1 readiness probe: agent files, .factory.yml, overlay skill, open PRs, providers."""
        repo = repo_full_name or self.config.target_repo
        repo_path = self._resolve_repo_path(repo)
        promoted_lessons = self.store.list_lessons(repo_full_name=repo, status="promoted")
        extra_invs = [les.rule_text for les in promoted_lessons]

        ctx: RepoRefinementContext | None = None
        base_sha = ""
        seq_counters: list[dict[str, Any]] = []
        if repo_path is not None:
            ctx = build_repo_refinement_context(
                repo_path,
                target_config_override=self.config.target_repo_config_override,
                factory_skill=self.config.refinement.skill,
                extra_invariants=extra_invs,
            )
            base_sha = _git_head_sha(repo_path)
            seq_counters = [
                c.model_dump()
                for c in probe_sequence_counters(
                    repo_path, ctx.target_config.refinement.collision_hotspots
                )
            ]

        open_pr_count = 0
        try:
            gh = self._github_provider()
            open_pr_count = len(gh.list_open_prs())
        except Exception:  # noqa: BLE001
            open_pr_count = 0

        providers_info = self.registry.describe_providers(self.config.refinement.providers)
        default_provider = self._effective_provider_name()
        fast_m, fast_e = self.config.refinement.resolve_frontier_tier(default_provider, "fast")
        std_m, std_e = self.config.refinement.resolve_frontier_tier(default_provider, "standard")
        deep_m, deep_e = self.config.refinement.resolve_frontier_tier(default_provider, "deep")

        return {
            "repo_full_name": repo,
            "default_branch": self.config.default_branch,
            "base_sha": base_sha or ("demo-sha" if self.demo_mode else ""),
            "local_repo_found": repo_path is not None,
            "detected_stack": ctx.target_config.stack if ctx else ("python" if self.demo_mode else "generic"),
            "factory_yml_found": bool(
                ctx and ctx.target_config.source.startswith((".vibefab", ".factory"))
            ),
            "agent_files": [af.path for af in ctx.agent_files] if ctx else (["AGENTS.md"] if self.demo_mode else []),
            "overlay_skill": (
                {
                    "name": ctx.overlay_skill.name,
                    "path": ctx.overlay_skill.path,
                    "source": ctx.overlay_skill.source,
                    "has_learned_invariants": bool(ctx.overlay_skill.learned_invariants),
                }
                if (ctx and ctx.overlay_skill)
                else None
            ),
            "grill_skill": (
                {
                    "name": ctx.grill_skill.name,
                    "path": ctx.grill_skill.path,
                    "source": ctx.grill_skill.source,
                }
                if (ctx and ctx.grill_skill)
                else {
                    "name": "vibefab-grill-me",
                    "path": ".agents/skills/vibefab-grill-me/SKILL.md",
                    "source": "bundled_core",
                }
            ),
            "frozen_boundaries": ctx.frozen_boundaries if ctx else [],
            "standing_invariants": ctx.standing_invariants if ctx else extra_invs,
            "sequence_counters": seq_counters,
            "open_pr_count": open_pr_count,
            "pending_lessons_count": len(self.store.list_lessons(repo_full_name=repo, status="pending")),
            "default_provider": default_provider,
            "default_model": "mock-frontier" if self.demo_mode else self.config.refinement.model,
            "default_effort": self.config.refinement.effort,
            "grounding_mode": self.config.refinement.grounding_mode,
            "refinement_depth": self.config.refinement.refinement_depth,
            "require_cold_dor_audit": self.config.refinement.require_cold_dor_audit,
            "enable_legacy_dor_audit": self.config.refinement.enable_legacy_dor_audit,
            "frontier_tiers": {
                "fast": {"model": fast_m, "effort": fast_e},
                "standard": {"model": std_m, "effort": std_e},
                "deep": {"model": deep_m, "effort": deep_e},
            },
            "adr_default_mode": self.config.refinement.adr_default_mode,
            "default_queue_label": self.config.refinement.default_queue_label,
            "providers": providers_info,
        }

    def create_session(
        self,
        *,
        title: str,
        raw_input: str = "",
        mode: RefinementMode = "idea",
        refinement_depth: RefinementDepth | None = None,
        source_issue_number: int | None = None,
        source_audit_id: str | None = None,
        source_audit_finding_ids: list[str] | None = None,
        adr_policy: ADRPolicyMode = "auto",
        sanitization_enabled: bool = False,
        grill_enabled: bool | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        overlay_skill: str | None = None,
        repo_full_name: str | None = None,
    ) -> RefinementSession:
        repo = repo_full_name or self.config.target_repo
        eff_title = title.strip()
        eff_input = raw_input.strip()

        if source_issue_number is not None and (not eff_title or not eff_input):
            try:
                issue = self._github_provider().get_issue(source_issue_number)
                if not eff_title:
                    eff_title = issue.title
                if not eff_input:
                    eff_input = issue.body
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not hydrate source issue #%s: %s", source_issue_number, exc)

        if not eff_title:
            eff_title = f"Refine Issue #{source_issue_number}" if source_issue_number else "Untitled Initiative"

        repo_path = self._resolve_repo_path(repo)
        base_sha = _git_head_sha(repo_path) if repo_path else ("demo-sha" if self.demo_mode else "")

        eff_provider = self._effective_provider_name(provider)
        if model and model.strip():
            eff_model = model.strip()
        elif self.demo_mode:
            eff_model = "mock-frontier"
        elif self.registry.resolve_name(eff_provider) != self.registry.resolve_name(
            self.config.refinement.provider
        ):
            eff_model = self.registry.create(
                eff_provider,
                self.config.refinement.provider_options(eff_provider),
            ).default_model
        else:
            eff_model = self.config.refinement.model.strip()
        eff_effort = (effort or self.config.refinement.effort).strip().lower()
        eff_depth: RefinementDepth = refinement_depth or self.config.refinement.refinement_depth
        eff_grill = (
            (mode == "idea" and refinement_depth != "fast")
            if grill_enabled is None
            else bool(grill_enabled)
        )
        cleaned_audit_id = (source_audit_id or "").strip() or None
        cleaned_audit_fids = list(
            dict.fromkeys(
                fid.strip() for fid in (source_audit_finding_ids or []) if fid and fid.strip()
            )
        )

        session = RefinementSession(
            id=f"refine-{uuid.uuid4().hex[:10]}",
            repo_full_name=repo,
            base_branch=self.config.default_branch,
            base_sha=base_sha,
            title=eff_title,
            mode=mode,
            refinement_depth=eff_depth,
            raw_input=eff_input,
            source_issue_number=source_issue_number,
            source_audit_id=cleaned_audit_id,
            source_audit_finding_ids=cleaned_audit_fids,
            adr_policy=adr_policy,
            sanitization_enabled=sanitization_enabled,
            grill_enabled=eff_grill,
            stage="intake",
            provider=eff_provider,
            model=eff_model,
            effort=eff_effort,
            overlay_skill=overlay_skill,
            adr_mode_selected=self.config.refinement.adr_default_mode,
        )
        return self.store.save_session(session)

    def is_session_running(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._cancel_events

    def update_session(
        self,
        session_id: str,
        patch: dict[str, Any],
    ) -> RefinementSession:
        """Update session metadata or structured artifacts, refreshing deterministic DoR on draft edits."""
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(f"Refinement session '{session_id}' not found.")
        for field in (
            "title",
            "raw_input",
            "mode",
            "refinement_depth",
            "adr_policy",
            "sanitization_enabled",
            "grill_enabled",
            "provider",
            "model",
            "effort",
            "overlay_skill",
            "adr_mode_selected",
        ):
            if field in patch and patch[field] is not None:
                setattr(session, field, patch[field])
        if "grounding" in patch and isinstance(patch["grounding"], dict):
            session.grounding = GroundingReport.model_validate(patch["grounding"])
        if "refinement" in patch and isinstance(patch["refinement"], dict):
            session.refinement = RefinementPlan.model_validate(patch["refinement"])
        if "draft" in patch and isinstance(patch["draft"], dict):
            session.draft = RefinementDraft.model_validate(patch["draft"])
            ordered, _ = toposort_draft_stories(session.draft.stories)
            session.draft.stories = ordered
            repo_path, repo_ctx = self._load_repo_context(session)
            session.dor_report = run_deterministic_dor_checks(
                draft=session.draft,
                grounding=session.grounding,
                repo_path=repo_path,
                repo_context=repo_ctx,
                sanitization_enabled=session.sanitization_enabled,
            )
        return self.store.save_session(session)

    def _begin_stage(self, session_id: str, stage_name: str) -> tuple[RefinementSession, threading.Event]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(f"Refinement session '{session_id}' not found.")
        with self._lock:
            if session_id in self._cancel_events:
                running = session.active_stage_running or "another stage"
                raise RuntimeError(
                    f"Session '{session_id}' is already running '{running}'."
                )
            cancel_ev = threading.Event()
            self._cancel_events[session_id] = cancel_ev
        try:
            session.active_stage_running = stage_name
            session.last_error = None
            session.activities.append(
                {
                    "stage": stage_name,
                    "kind": "stage",
                    "label": f"Started {stage_name}",
                    "status": "running",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            self.store.save_session(session)
        except Exception:
            with self._lock:
                self._cancel_events.pop(session_id, None)
            raise
        return session, cancel_ev

    def _finish_stage(self, session: RefinementSession, *, error: str | None = None) -> RefinementSession:
        with self._lock:
            self._cancel_events.pop(session.id, None)
        session.active_stage_running = None
        if error:
            session.last_error = error
            session.activities.append(
                {
                    "stage": session.stage,
                    "kind": "error",
                    "label": error[:200],
                    "status": "error",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        return self.store.save_session(session)

    def cancel_session(self, session_id: str, *, clear_stale: bool = False) -> bool:
        with self._lock:
            ev = self._cancel_events.get(session_id)
            if ev is not None:
                ev.set()
                return True
        if clear_stale:
            session = self.store.get_session(session_id)
            if session is not None and session.active_stage_running:
                self._finish_stage(session, error="Canceled by user.")
                return True
        return False

    def _load_repo_context(
        self,
        session: RefinementSession,
        *,
        touched_subdirs: list[str] | None = None,
    ) -> tuple[Path | None, RepoRefinementContext | None]:
        repo_path = self._resolve_repo_path(session.repo_full_name)
        promoted = [
            les.rule_text
            for les in self.store.list_lessons(repo_full_name=session.repo_full_name, status="promoted")
        ]
        if repo_path is None:
            return None, None
        ctx = build_repo_refinement_context(
            repo_path,
            target_config_override=self.config.target_repo_config_override,
            override_skill=session.overlay_skill,
            factory_skill=self.config.refinement.skill,
            touched_subdirs=touched_subdirs,
            extra_invariants=promoted,
        )
        return repo_path, ctx

    def _invoke_frontier(
        self,
        *,
        session: RefinementSession,
        stage: str,
        core_skill_name: str,
        task_body: str,
        json_schema: dict[str, Any],
        required_keys: tuple[str, ...],
        repo_path: Path | None,
        repo_context: RepoRefinementContext | None,
        resume_session: bool,
        model_override: str | None = None,
        effort_override: str | None = None,
        on_event: EventCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> FrontierTurnResult:
        eff_ctx = repo_context or RepoRefinementContext(
            repo_root=str(repo_path or Path.cwd()),
            target_config=TargetRepoConfig(),
        )
        prompt, skill_label = compose_refinement_prompt(
            core_skill_name=core_skill_name,
            repo_context=eff_ctx,
            task_body=task_body,
            json_schema=json_schema,
        )
        provider_name = self._effective_provider_name(session.provider)
        opts = self.config.refinement.provider_options(provider_name)
        provider = self.registry.create(provider_name, opts)

        def _forward(ev: dict[str, Any]) -> None:
            entry = {
                "stage": stage,
                "kind": ev.get("kind", "tool"),
                "label": ev.get("label") or ev.get("type", "activity"),
                "status": ev.get("status", "running"),
                "timestamp": datetime.now(UTC).isoformat(),
            }
            session.activities.append(entry)
            if on_event is not None:
                on_event({"type": "refinement_event", "session_id": session.id, **entry})

        req = FrontierTurnRequest(
            prompt=prompt,
            worktree_path=repo_path or Path.cwd(),
            model=model_override or session.model,
            effort=effort_override or session.effort,
            json_schema=json_schema,
            required_keys=required_keys,
            session_id=session.frontier_conversation_id if resume_session and session.frontier_conversation_id else None,
            timeout_seconds=self.config.refinement.timeout_seconds,
            read_only=True,
            skill_name=skill_label,
            skill_path=eff_ctx.overlay_skill.path if eff_ctx.overlay_skill else "",
            repo_name=session.repo_full_name,
            stage=stage,
        )
        result = provider.run_turn(req, on_event=_forward, cancel_event=cancel_event)
        if resume_session and result.conversation_id:
            session.frontier_conversation_id = result.conversation_id
        session.total_usage = _add_usage(session.total_usage, result.usage)
        self.store.record_turn(
            RefinementTurnRecord(
                session_id=session.id,
                stage=stage,
                provider=result.provider,
                model=result.model,
                effort=result.effort,
                skill_used=result.skill_used or skill_label,
                conversation_id=result.conversation_id,
                duration_seconds=result.duration_seconds,
                usage=result.usage,
                status="ok",
            )
        )
        return result

    def _extract_transcript_failure_snippet(self, transcript_path: str) -> str:
        """Read a concise failure summary from a saved role event transcript JSON if available."""
        if not transcript_path:
            return ""
        candidates = [Path(transcript_path)]
        if self.audit_store is not None and not Path(transcript_path).is_absolute():
            candidates.append(self.audit_store.db_path.parent.parent / transcript_path)
        for cand in candidates:
            if not cand.is_file():
                continue
            try:
                data = json.loads(cand.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            so = data.get("structured_output")
            if not isinstance(so, dict):
                continue
            parts: list[str] = []
            summary = str(so.get("summary") or "").strip()
            if summary:
                parts.append(summary[:320])
            for key in ("failures", "failing_checks", "findings", "blocking_issues"):
                items = so.get(key)
                if isinstance(items, list) and items:
                    for item in items[:2]:
                        if isinstance(item, dict):
                            desc = str(
                                item.get("description")
                                or item.get("message")
                                or item.get("title")
                                or item
                            ).strip()
                        else:
                            desc = str(item).strip()
                        if desc:
                            parts.append(desc[:220])
                    break
            if parts:
                return " | ".join(parts)[:520]
        return ""

    def _build_prior_run_history_markdown(self, session: RefinementSession) -> str:
        """Build a concise diagnostic block of prior failed runs when re-refining an existing issue."""
        if session.mode != "existing_issue" or session.source_issue_number is None:
            return ""
        issue_num = session.source_issue_number
        bullet_lines: list[str] = []
        failed_count = 0

        if self.audit_store is not None:
            try:
                runs = [
                    r
                    for r in self.audit_store.list_runs(
                        limit=100, target_repo=session.repo_full_name
                    )
                    if r.issue_number == issue_num
                ]
            except Exception as exc:  # noqa: BLE001
                logger.debug("Could not query audit runs for issue #%s: %s", issue_num, exc)
                runs = []

            failed_runs = [
                r
                for r in runs
                if r.final_status.value != "status:done" or (r.rework_cycles > 0 and not r.pr_number)
            ]
            failed_count = len(failed_runs)
            for run in failed_runs[:4]:
                uncached = max(
                    0, run.usage.prompt_tokens - run.usage.cached_tokens
                ) + run.usage.completion_tokens
                reason = (run.reason or "Unknown failure").strip().replace("\n", " ")[:320]
                bullet_lines.append(
                    f"- **Run `{run.run_id}`** (`{run.final_status.value}`, "
                    f"`rework_cycles={run.rework_cycles}`, `{uncached:,}` uncached / "
                    f"`{run.usage.total_tokens:,}` total tokens): {reason}"
                )
                try:
                    role_events = self.audit_store.get_role_events(run.run_id)
                except Exception:  # noqa: BLE001
                    role_events = []
                failing_evs = [
                    ev
                    for ev in role_events
                    if str(ev.get("decision") or "").lower()
                    in {"fail", "reject", "request_changes", "blocked", "error"}
                ]
                for ev in failing_evs[-2:]:
                    snippet = self._extract_transcript_failure_snippet(
                        str(ev.get("transcript_path") or "")
                    )
                    if snippet:
                        bullet_lines.append(
                            f"  - Failing `{ev.get('role')}` (iter {ev.get('iteration')}): {snippet}"
                        )

        if not bullet_lines:
            try:
                issue = self._github_provider().get_issue(issue_num)
                for comment in reversed(issue.comments):
                    body = comment.body or ""
                    if (
                        "<!-- vibefab-status -->" in body
                        or "<!-- software-factory-status -->" in body
                    ) and (
                        "Escalation Diagnostic" in body
                        or "status:needs-human" in body
                        or "status:blocked" in body
                    ):
                        snippet = " ".join(body.strip().splitlines())[:420]
                        bullet_lines.append(f"- **GitHub Status Diagnostic:** {snippet}")
                        failed_count = max(failed_count, 1)
                        break
            except Exception:  # noqa: BLE001
                pass

        if not bullet_lines:
            return ""

        return (
            f"\n### Prior Autonomous Execution Failure History (Issue #{issue_num})\n"
            f"This existing issue already has **{failed_count} failed/escalated run(s)** on the "
            "autonomous coding worker:\n"
            + "\n".join(bullet_lines)
            + "\n\n"
            "**PRIOR-FAILURE REFINEMENT GUIDANCE:** Split Issue "
            f"#{issue_num} into separate GitHub stories **ONLY** if it genuinely bundles multiple "
            "independent features or exceeds single-PR ceilings (>2,500 LOC, >3 unrelated "
            "subsystems, or >1 DB migration). If it is a single cohesive human feature (e.g. one "
            "storage driver or vertical capability up to ~2,000 LOC), keep it as **1 unified "
            "human-recognizable Story** rather than shattering it into synthetic Part 1/Part 2 "
            "micro-issues — instead annotate it to run with **Frontier `Plan` + Multi-Step Local "
            "`Build`** (`plan:frontier` label if helpful, crisp seam boundaries in `contract_spec`, "
            "and targeted verification commands).\n"
        )

    def _build_grounded_context_markdown(
        self,
        session: RefinementSession,
        *,
        max_raw_input_chars: int = 8000,
    ) -> str:
        """Build a concise, reusable grounded-context block shared by Slice, Refine, Auto-Fix, and DoR Audit."""
        header_lines = [
            "### Initiative Context",
            f"- **Title:** {session.title}",
            f"- **Repository:** `{session.repo_full_name}` (branch `{session.base_branch}`)",
            f"- **Mode:** `{session.mode}`"
            + (
                f" (Source Issue #{session.source_issue_number})"
                if session.source_issue_number is not None
                else ""
            ),
            f"- **ADR Mode:** `{session.adr_mode_selected}`",
        ]
        raw = (session.raw_input or "").strip()
        if len(raw) > max_raw_input_chars:
            raw = (
                raw[:max_raw_input_chars].rstrip()
                + f"\n... [truncated {len(raw) - max_raw_input_chars} chars]"
            )

        sections: list[str] = [
            "\n".join(header_lines),
            f"### Raw Requirements\n{raw or '(none)'}",
        ]

        prior_history = self._build_prior_run_history_markdown(session).strip()
        if prior_history:
            sections.append(prior_history)

        if session.grounding is not None:
            g = session.grounding
            grounding_facts: dict[str, Any] = {
                "base_sha": g.base_sha or session.base_sha,
                "detected_stack": g.detected_stack,
                "candidate_modules": [m.model_dump() for m in g.candidate_modules],
                "frozen_boundaries": [f.model_dump() for f in g.frozen_boundaries],
                "sequence_counters": [s.model_dump() for s in g.sequence_counters],
                "open_pr_collisions": [c.model_dump() for c in g.open_pr_collisions],
                "verification_commands": g.verification_commands,
            }
            if g.summary.strip():
                grounding_facts["summary"] = g.summary.strip()
            sections.append(
                "### Grounded Repository Facts (GroundingReport)\n"
                f"```json\n{json.dumps(grounding_facts, indent=2)}\n```"
            )
        elif session.base_sha:
            sections.append(
                "### Grounded Repository Facts (GroundingReport)\n"
                f"```json\n{json.dumps({'base_sha': session.base_sha}, indent=2)}\n```"
            )

        decision_lines: list[str] = [
            "### Locked Human & Architectural Decisions",
            f"- **Selected ADR Mode:** `{session.adr_mode_selected}`",
        ]
        if session.refinement is not None:
            if session.refinement.decision_cards:
                locked_cards = [
                    {
                        "id": dc.id,
                        "title": dc.title,
                        "category": dc.category,
                        "question": dc.question,
                        "selected_option_id": dc.selected_option_id,
                        "locked_answer": _format_answer_summary(dc),
                        **(
                            {"custom_answer": dc.custom_answer.strip()}
                            if dc.custom_answer.strip()
                            else {}
                        ),
                    }
                    for dc in session.refinement.decision_cards
                ]
                decision_lines.append(
                    "#### Locked Decision Cards\n"
                    f"```json\n{json.dumps(locked_cards, indent=2)}\n```"
                )
            if session.refinement.inline_technical_decisions:
                decision_lines.append(
                    "#### Locked Inline Technical Decisions\n"
                    + "\n".join(
                        f"- {item.strip()}"
                        for item in session.refinement.inline_technical_decisions
                        if item.strip()
                    )
                )
            adr = session.refinement.adr_proposal
            if adr.required or adr.markdown.strip():
                adr_md = adr.markdown.strip()
                if len(adr_md) > 4000:
                    adr_md = (
                        adr_md[:4000].rstrip()
                        + f"\n... [truncated {len(adr_md) - 4000} chars]"
                    )
                adr_block = [
                    "#### Locked ADR Proposal",
                    f"- **Path:** `{adr.path or '(unspecified)'}`",
                    f"- **Title:** {adr.title or session.title}",
                ]
                if adr_md:
                    adr_block.append(f"\n{adr_md}")
                decision_lines.append("\n".join(adr_block))
        sections.append("\n\n".join(decision_lines))

        if (
            session.refinement is not None
            and session.refinement.grill is not None
            and (
                session.refinement.grill.active
                or session.refinement.grill.exchanges
                or session.refinement.grill.shared_understanding_summary.strip()
            )
        ):
            gr = session.refinement.grill
            qa_lines = "\n".join(
                f"{ex.turn}. **[{ex.branch}]** {ex.question.question}\n"
                f"   - **Locked Decision:** {ex.answer_summary}"
                for ex in gr.exchanges
            )
            grill_parts = [
                "### Grill Me Shared Understanding & Locked Q&A Transcript",
                gr.shared_understanding_summary or "(none)",
            ]
            if qa_lines:
                grill_parts.append(qa_lines)
            sections.append("\n\n".join(grill_parts))

        return "\n\n".join(sections)

    def _fetch_open_prs_with_files(self) -> list[tuple[PullRequestInfo, list[str]]]:
        result: list[tuple[PullRequestInfo, list[str]]] = []
        try:
            gh = self._github_provider()
            for pr in gh.list_open_prs():
                files: list[str] = []
                if hasattr(gh, "list_pr_files"):
                    try:
                        files = gh.list_pr_files(pr.number)
                    except Exception:  # noqa: BLE001
                        files = []
                result.append((pr, files))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to list open PRs during grounding: %s", exc)
        return result

    # ------------------------------------------------------------------
    # Stage 2: Live Repo Grounding & Collision Radar (Deterministic / Local / Frontier)
    # ------------------------------------------------------------------

    def resolve_depth(self, session: RefinementSession) -> Literal["fast", "full"]:
        """Resolve effective refinement depth (`fast` vs `full`) for a session."""
        return resolve_effective_refinement_depth(
            session,
            default_depth=self.config.refinement.refinement_depth,
        )

    def _enrich_grounding_with_local_llm(
        self,
        *,
        session: RefinementSession,
        report: GroundingReport,
        on_event: EventCallback | None = None,
    ) -> GroundingReport:
        """Enrich deterministic GroundingReport with one fast local LLM call (0 Frontier tokens)."""
        started = time.monotonic()
        gateway = self._local_gateway or LiteLLMGateway()
        role_cfg = self.config.role_config(RoleName.SPEC)
        mod_list = [m.model_dump() for m in report.candidate_modules[:12]]
        prompt = (
            "You are assisting VibeFab Refinement Stage 2 (Local Repo Grounding).\n"
            "Given the deterministic grounding report below, refine the concise 1-sentence `summary` "
            "and optionally clarify `role` / `pattern_notes` for existing candidate modules.\n"
            "Return ONLY a JSON object with keys `summary` (string) and `module_notes` "
            "(list of `{path, role, pattern_notes}`). Do NOT invent file paths.\n\n"
            f"Title: {session.title}\n"
            f"Mode: {session.mode}\n"
            f"Raw Input:\n{(session.raw_input or '(none)')[:3000]}\n\n"
            f"Deterministic Candidate Modules:\n{json.dumps(mod_list, indent=2)}\n"
        )
        try:
            resp = gateway.complete(
                role=RoleName.SPEC,
                model_config=role_cfg,
                messages=[
                    {
                        "role": "system",
                        "content": "Return strictly valid JSON with keys `summary` and `module_notes`.",
                    },
                    {"role": "user", "content": prompt},
                ],
                tools=None,
            )
            parsed = extract_json_object_from_text(resp.content)
            enriched = report.model_copy(deep=True)
            enriched.grounding_mode = "local"
            new_summary = str(parsed.get("summary") or "").strip()
            if new_summary:
                enriched.summary = new_summary
            raw_notes = parsed.get("module_notes")
            if isinstance(raw_notes, list):
                notes_by_path: dict[str, dict[str, str]] = {}
                for item in raw_notes:
                    if isinstance(item, dict) and str(item.get("path") or "").strip():
                        p = str(item["path"]).strip()
                        notes_by_path[p] = {
                            "role": str(item.get("role") or "").strip(),
                            "pattern_notes": str(item.get("pattern_notes") or "").strip(),
                        }
                for mod in enriched.candidate_modules:
                    upd = notes_by_path.get(mod.path)
                    if upd:
                        if upd["role"]:
                            mod.role = upd["role"]
                        if upd["pattern_notes"]:
                            mod.pattern_notes = upd["pattern_notes"]

            duration = round(time.monotonic() - started, 2)
            local_usage = TokenUsage(
                prompt_tokens=resp.usage.prompt_tokens,
                cached_tokens=resp.usage.cached_tokens,
                completion_tokens=resp.usage.completion_tokens,
                estimated_cost_usd=0.0,
            )
            self.store.record_turn(
                RefinementTurnRecord(
                    session_id=session.id,
                    stage="grounding_local",
                    provider="local",
                    model=role_cfg.model,
                    effort="local",
                    skill_used="deterministic+local",
                    duration_seconds=duration,
                    usage=local_usage,
                    status="ok",
                )
            )
            entry = {
                "stage": "grounding",
                "kind": "tool",
                "label": (
                    f"Local LLM grounding ({role_cfg.model}) enriched {len(enriched.candidate_modules)} "
                    "candidate module(s) (0 Frontier tokens)"
                ),
                "status": "ok",
                "timestamp": datetime.now(UTC).isoformat(),
            }
            session.activities.append(entry)
            if on_event is not None:
                on_event({"type": "refinement_event", "session_id": session.id, **entry})
            return enriched
        except Exception as exc:  # noqa: BLE001
            logger.warning("Local LLM grounding enrichment failed; keeping deterministic grounding: %s", exc)
            fallback = report.model_copy(deep=True)
            fallback.grounding_mode = "deterministic"
            session.activities.append(
                {
                    "stage": "grounding",
                    "kind": "check",
                    "label": f"Local LLM grounding unavailable ({str(exc)[:120]}); kept deterministic grounding (0 Frontier tokens)",
                    "status": "warn",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            return fallback

    def _build_grounding_report(
        self,
        *,
        session: RefinementSession,
        repo_path: Path | None,
        repo_ctx: RepoRefinementContext | None,
        open_prs: list[tuple[PullRequestInfo, list[str]]],
        grounding_mode: RefinementGroundingMode,
        on_event: EventCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> GroundingReport:
        det_sequences = (
            probe_sequence_counters(repo_path, repo_ctx.target_config.refinement.collision_hotspots)
            if (repo_path and repo_ctx)
            else []
        )
        det_collisions = (
            probe_open_pr_collisions(open_prs, repo_ctx.target_config.refinement.collision_hotspots)
            if repo_ctx
            else []
        )

        if grounding_mode in ("deterministic", "local"):
            if self.demo_mode:
                report = _demo_grounding(session, repo_ctx, open_prs)
                report.grounding_mode = "deterministic"
                if det_sequences:
                    report.sequence_counters = det_sequences
            else:
                base_sha = _git_head_sha(repo_path) if repo_path else session.base_sha
                report = build_deterministic_grounding(
                    session=session,
                    repo_path=repo_path,
                    repo_context=repo_ctx,
                    open_prs=open_prs,
                    base_sha=base_sha,
                )

            entry = {
                "stage": "grounding",
                "kind": "tool",
                "label": (
                    f"Deterministic grounding on origin/{session.base_branch} "
                    f"({len(report.candidate_modules)} module(s), {len(report.open_pr_collisions)} PR(s), "
                    "0 Frontier tokens)"
                ),
                "status": "ok",
                "timestamp": datetime.now(UTC).isoformat(),
            }
            session.activities.append(entry)
            if on_event is not None:
                on_event({"type": "refinement_event", "session_id": session.id, **entry})

            if grounding_mode == "local":
                return self._enrich_grounding_with_local_llm(
                    session=session,
                    report=report,
                    on_event=on_event,
                )
            return report

        # Legacy Frontier grounding (`grounding_mode == "frontier"`)
        if self._effective_provider_name(session.provider) == "mock":
            report = _demo_grounding(session, repo_ctx, open_prs)
            report.grounding_mode = "frontier"
            if det_sequences:
                report.sequence_counters = det_sequences
            session.total_usage = _add_usage(
                session.total_usage,
                TokenUsage(prompt_tokens=3400, completion_tokens=820, estimated_cost_usd=0.04),
            )
            session.activities.append(
                {
                    "stage": "grounding",
                    "kind": "tool",
                    "label": f"vibefab-repo-scout grounded origin/{session.base_branch} ({len(report.open_pr_collisions)} PRs audited)",
                    "status": "ok",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            return report

        open_prs_summary = [
            {"pr_number": pr.number, "title": pr.title, "head_branch": pr.head_branch, "files": files[:40]}
            for pr, files in open_prs[:25]
        ]
        prior_history = self._build_prior_run_history_markdown(session)
        task_body = (
            f"## Initiative To Ground\n"
            f"- **Repository:** `{session.repo_full_name}` (branch `{session.base_branch}`)\n"
            f"- **Mode:** `{session.mode}`\n"
            f"- **Title:** {session.title}\n\n"
            f"### Raw Requirements\n{session.raw_input or '(none)'}\n"
            f"{prior_history}\n"
            f"### Pre-Fetched Active Open PRs ({len(open_prs_summary)})\n"
            f"```json\n{json.dumps(open_prs_summary, indent=2)}\n```\n\n"
            f"### Pre-Probed Sequence Counters\n"
            f"```json\n{json.dumps([c.model_dump() for c in det_sequences], indent=2)}\n```\n"
        )
        res = self._invoke_frontier(
            session=session,
            stage="grounding",
            core_skill_name="vibefab-repo-scout",
            task_body=task_body,
            json_schema=GroundingReport.model_json_schema(),
            required_keys=("candidate_modules",),
            repo_path=repo_path,
            repo_context=repo_ctx,
            resume_session=True,
            on_event=on_event,
            cancel_event=cancel_event,
        )
        report = GroundingReport.model_validate(res.payload)
        report.grounding_mode = "frontier"
        if not report.sequence_counters and det_sequences:
            report.sequence_counters = det_sequences
        if not report.open_pr_collisions and det_collisions:
            report.open_pr_collisions = det_collisions
        if repo_ctx:
            report.discovered_agent_files = [a.path for a in repo_ctx.agent_files]
            report.overlay_skill = repo_ctx.overlay_skill.path if repo_ctx.overlay_skill else None
            report.factory_yml_found = repo_ctx.target_config.source.startswith(
                (".vibefab", ".factory")
            )
            if not report.verification_commands:
                report.verification_commands = dict(
                    repo_ctx.target_config.commands.ordered_verification_steps()
                )
        return report

    def run_grounding(
        self,
        session_id: str,
        *,
        grounding_mode: RefinementGroundingMode | None = None,
        on_event: EventCallback | None = None,
    ) -> RefinementSession:
        session, cancel_ev = self._begin_stage(session_id, "grounding")
        try:
            repo_path, repo_ctx = self._load_repo_context(session)
            open_prs = self._fetch_open_prs_with_files()
            eff_mode: RefinementGroundingMode = grounding_mode or self.config.refinement.grounding_mode
            report = self._build_grounding_report(
                session=session,
                repo_path=repo_path,
                repo_ctx=repo_ctx,
                open_prs=open_prs,
                grounding_mode=eff_mode,
                on_event=on_event,
                cancel_event=cancel_ev,
            )
            session.grounding = report
            if report.base_sha:
                session.base_sha = report.base_sha
            session.stage = "grounding"
            return self._finish_stage(session)
        except Exception as exc:  # noqa: BLE001
            self._finish_stage(session, error=str(exc))
            raise

    # ------------------------------------------------------------------
    # 1-Shot Fast Refine Mode (Deterministic Grounding + 1 Frontier Call + Deterministic DoR)
    # ------------------------------------------------------------------

    def _resolve_fast_refine_model_effort(
        self,
        session: RefinementSession,
        provider_name: str,
        *,
        model_override: str | None = None,
        effort_override: str | None = None,
    ) -> tuple[str, str, FrontierTier]:
        """Pick `fast` tier (bugs/issues) or `standard` tier (security) without burning heavy defaults."""
        tier: FrontierTier = "standard" if session.mode == "security" else "fast"
        tier_model, tier_effort = self.config.refinement.resolve_frontier_tier(provider_name, tier)

        heavy_default_model = self.config.refinement.model.strip()
        heavy_default_effort = self.config.refinement.effort.strip().lower()
        provider_default_model = ""
        try:
            provider_default_model = self.registry.create(
                provider_name,
                self.config.refinement.provider_options(provider_name),
            ).default_model
        except Exception:  # noqa: BLE001
            provider_default_model = heavy_default_model

        if model_override and model_override.strip():
            eff_model = model_override.strip()
        elif (
            session.model
            and session.model.strip()
            and session.model.strip() not in {heavy_default_model, provider_default_model, "mock-frontier"}
        ):
            eff_model = session.model.strip()
        else:
            eff_model = tier_model

        if effort_override and effort_override.strip():
            eff_effort = effort_override.strip().lower()
        elif (
            session.effort
            and session.effort.strip().lower()
            and session.effort.strip().lower() != heavy_default_effort
        ):
            eff_effort = session.effort.strip().lower()
        else:
            eff_effort = tier_effort

        return eff_model, eff_effort, tier

    @staticmethod
    def _demo_fast_draft(
        session: RefinementSession,
        *,
        priority_override: Literal["P0", "P1", "P2", "P3"] | None = None,
    ) -> RefinementDraft:
        g = session.grounding
        frozen = (
            [f.path for f in g.frozen_boundaries]
            if (g and g.frozen_boundaries)
            else [".github/workflows/**"]
        )
        verify_cmds = (
            list(g.verification_commands.values())
            if (g and g.verification_commands)
            else ["ruff check .", "pytest -q"]
        )
        target_mods = (
            [m.path for m in g.candidate_modules[:3]]
            if (g and g.candidate_modules)
            else ["src/core/service.py", "tests/test_service.py"]
        )
        base_title = session.title.strip() or "Targeted Fix"
        clean_title = base_title if base_title.startswith("[Story]") else f"[Story] {base_title}"
        eff_priority: Literal["P0", "P1", "P2", "P3"] = (
            priority_override or ("P0" if session.mode == "security" else "P1")
        )
        story = DraftStory(
            key="S1",
            title=clean_title,
            layer="Security" if session.mode == "security" else "Core",
            wave=1,
            parallel_lane="Main",
            depends_on_keys=[],
            priority=eff_priority,
            labels=["story", "security" if session.mode == "security" else "bug"],
            estimated_scope="~240 LOC · 2-3 files",
            problem_goal=(
                session.raw_input.strip()[:500]
                if session.raw_input.strip()
                else f"Remediate {base_title} with fail-closed validation and regression tests."
            ),
            target_modules=target_mods,
            contract_spec=(
                "Enforce fail-closed validation and exact typed error responses on the affected "
                "code paths without altering unrelated API surfaces."
            ),
            invariants=[
                "Fail closed on malformed, unauthorized, or boundary inputs before mutating state.",
                "Never log or leak secrets, raw tokens, or credentials in error paths.",
            ],
            non_goals=["Unrelated refactoring or modifying sibling modules outside target_modules."],
            frozen_boundaries=frozen,
            adversarial_edge_cases=[
                "Malformed / empty / oversized input boundary -> rejected fail-closed with typed 4xx/validation error before mutation",
                "Unauthorized or mismatched tenant/scope caller -> rejected deterministically with 403/auth error",
                "Concurrent or replayed invocation -> deterministic idempotent or conflict handling with zero partial writes",
            ],
            acceptance_criteria=[
                f"Targeted fix implemented in {', '.join(f'`{m}`' for m in target_mods[:2])} and positive regression test passes",
                "Dedicated negative tests verify all 3 adversarial edge cases and exact error codes",
                f"Zero diffs to frozen boundaries; `{' && '.join(verify_cmds)}` pass with 0 warnings",
            ],
            verification_commands=verify_cmds,
        )
        return RefinementDraft(
            epic=DraftEpic(
                create_epic=False,
                title=f"[Epic] {base_title}",
                summary=session.raw_input.strip()[:400] or base_title,
                labels=["epic"],
            ),
            stories=[story],
            rationale="1-Shot Fast Refine concise single-PR story verified by deterministic 10-point DoR.",
        )

    def run_fast_refine(
        self,
        session_id: str,
        *,
        auto_publish: bool = False,
        queue_label: str | None = None,
        adr_mode: str | None = None,
        priority_override: Literal["P0", "P1", "P2", "P3"] | None = None,
        extra_labels: list[str] | None = None,
        grounding_mode: RefinementGroundingMode | None = None,
        model_override: str | None = None,
        effort_override: str | None = None,
        max_stories: int | None = None,
        create_epic: bool | None = None,
        on_event: EventCallback | None = None,
    ) -> RefinementSession:
        """Run 1-Shot Fast Refine: Deterministic Grounding -> 1 Frontier Call -> Deterministic DoR."""
        session, cancel_ev = self._begin_stage(session_id, "fast_refine")
        try:
            repo_path, repo_ctx = self._load_repo_context(session)
            open_prs = self._fetch_open_prs_with_files()

            # Step 1: Deterministic (or Local) Grounding — 0 Frontier tokens!
            eff_ground_mode: RefinementGroundingMode = (
                grounding_mode if grounding_mode in ("deterministic", "local") else "deterministic"
            )
            report = self._build_grounding_report(
                session=session,
                repo_path=repo_path,
                repo_ctx=repo_ctx,
                open_prs=open_prs,
                grounding_mode=eff_ground_mode,
                on_event=on_event,
                cancel_event=cancel_ev,
            )
            session.grounding = report
            if report.base_sha:
                session.base_sha = report.base_sha

            touched = [m.path for m in report.candidate_modules]
            if touched and repo_path is not None:
                repo_path, repo_ctx = self._load_repo_context(session, touched_subdirs=touched)

            provider_name = self._effective_provider_name(session.provider)
            eff_model, eff_effort, tier = self._resolve_fast_refine_model_effort(
                session,
                provider_name,
                model_override=model_override,
                effort_override=effort_override,
            )

            # Step 2: ONE single Frontier call (tier `fast` or `standard`)
            eff_max_stories = max_stories or self.config.refinement.max_stories_per_epic
            if provider_name == "mock":
                draft = self._demo_fast_draft(session, priority_override=priority_override)
                session.total_usage = _add_usage(
                    session.total_usage,
                    TokenUsage(prompt_tokens=2400, completion_tokens=950, estimated_cost_usd=0.015),
                )
                self.store.record_turn(
                    RefinementTurnRecord(
                        session_id=session.id,
                        stage="fast_refine",
                        provider="mock",
                        model=eff_model,
                        effort=eff_effort,
                        skill_used=f"fast-refine:{tier}",
                        duration_seconds=0.1,
                        usage=TokenUsage(prompt_tokens=2400, completion_tokens=950, estimated_cost_usd=0.015),
                        status="ok",
                    )
                )
                session.activities.append(
                    {
                        "stage": "fast_refine",
                        "kind": "tool",
                        "label": (
                            f"1-Shot Fast Refine ({eff_model}/{eff_effort}, tier={tier}) "
                            f"drafted {len(draft.stories)} concise story/stories"
                        ),
                        "status": "ok",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
            else:
                grounded_ctx = self._build_grounded_context_markdown(session)
                task_body = (
                    "## Quick Draft (1-Shot) — Author Concise Human-Readable Story Card(s)\n"
                    f"- **Frontier Tier:** `{tier}` (single-shot; verified by deterministic sanity checks)\n"
                    f"- **Max Stories:** {eff_max_stories}\n\n"
                    "### Backlog Intake Quality Rules (Mandatory)\n"
                    "- **Human-Readable Stories Only:** Each GitHub Story MUST represent a **complete, recognizable human feature or capability** (e.g. 'Google Drive Storage Driver', 'User Authentication & Session Lifecycle') that leaves `main` wired and passing end-to-end.\n"
                    "- **Concise Contracts, Not Pseudocode:** Target **~25–50 lines per Story** covering Goal, Behavioral/Wire Contract, Key Invariants/Edge Cases, Acceptance Criteria, and Verification Command. NEVER write line-by-line implementation pseudocode or bloated essays.\n"
                    "- **NO Synthetic Micro-Tickets:** NEVER split a single human feature into `'Part 1'`, `'Part 2'`, `'JSON Serializer Only'`, or `'Mock Server Faults Only'` micro-issues — VibeFab's `Plan` + Multi-Step `Build` handles internal step decomposition automatically on one branch!\n"
                    "- Keep `target_modules` grounded in verified repository paths from the GroundingReport below, and set `epic.create_epic: false` when 1–2 standalone stories suffice.\n"
                    "- Satisfy deterministic structural checks on the first pass:\n"
                    "  1. Every story title MUST start with `[Story] ` and include the `story` label.\n"
                    "  2. List verified `target_modules` (max 1 sequential migration per story) and acyclic `depends_on_keys`.\n"
                    "  3. Provide a concise, unambiguous `contract_spec` (exact endpoints, signatures, status/error codes).\n"
                    "  4. Include `frozen_boundaries` and `non_goals` matching repository rules.\n"
                    "  5. Include concrete `adversarial_edge_cases` (at least 3) with expected fail-closed behavior.\n"
                    "  6. Include at least 2 objective, verifiable `acceptance_criteria` and exact `verification_commands`.\n"
                    "  7. Sequence any direct open-PR hotspot collision in `depends_on_issues`.\n\n"
                    f"{grounded_ctx}\n"
                )
                res = self._invoke_frontier(
                    session=session,
                    stage="fast_refine",
                    core_skill_name="vibefab-story-slicer",
                    task_body=task_body,
                    json_schema=RefinementDraft.model_json_schema(),
                    required_keys=("stories",),
                    repo_path=repo_path,
                    repo_context=repo_ctx,
                    resume_session=False,
                    model_override=eff_model,
                    effort_override=eff_effort,
                    on_event=on_event,
                    cancel_event=cancel_ev,
                )
                draft = RefinementDraft.model_validate(res.payload)

            if create_epic is not None:
                draft.epic.create_epic = create_epic

            if max_stories is not None and max_stories > 0 and len(draft.stories) > max_stories:
                ordered_trim, _ = toposort_draft_stories(draft.stories)
                kept = ordered_trim[:max_stories]
                kept_keys = {st.key for st in kept}
                for st in kept:
                    st.depends_on_keys = [k for k in st.depends_on_keys if k in kept_keys]
                draft.stories = kept

            if priority_override is not None:
                for st in draft.stories:
                    st.priority = priority_override

            if extra_labels:
                for st in draft.stories:
                    existing_lower = {lbl.strip().lower() for lbl in st.labels if lbl.strip()}
                    for raw_lbl in extra_labels:
                        clean_lbl = raw_lbl.strip()
                        if clean_lbl and clean_lbl.lower() not in existing_lower:
                            st.labels.append(clean_lbl)
                            existing_lower.add(clean_lbl.lower())

            # Step 3: Deterministic Auto-Repair + Deterministic DoR Validation ONLY (0 Frontier tokens!)
            repaired_draft, repair_notes = repair_draft_deterministically(
                draft,
                grounding=session.grounding,
                repo_context=repo_ctx,
            )
            if repair_notes:
                session.activities.append(
                    {
                        "stage": "fast_refine",
                        "kind": "check",
                        "label": f"Auto-repaired {len(repair_notes)} deterministic DoR omission(s) (0 Frontier tokens)",
                        "status": "ok",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )

            det_report = run_deterministic_dor_checks(
                draft=repaired_draft,
                grounding=session.grounding,
                repo_path=repo_path,
                repo_context=repo_ctx,
                sanitization_enabled=session.sanitization_enabled,
            )
            session.draft = repaired_draft
            session.dor_report = det_report
            session.stage = "ready_to_publish" if det_report.overall_passed else "dor_audit"
            session.activities.append(
                {
                    "stage": "fast_refine",
                    "kind": "check",
                    "label": (
                        f"Fast Refine complete ({eff_model}/{eff_effort}) — Deterministic 10-Point DoR: PASS "
                        "(ready to publish; optional Cold Frontier DoR Audit still available)"
                        if det_report.overall_passed
                        else f"Fast Refine drafted {len(repaired_draft.stories)} story/stories — "
                        f"Deterministic DoR found {det_report.failing_gate_count} blocking failure(s)"
                    ),
                    "status": "ok" if det_report.overall_passed else "warn",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            session = self._finish_stage(session)
        except Exception as exc:  # noqa: BLE001
            self._finish_stage(session, error=str(exc))
            raise

        if auto_publish and session.dor_report is not None and session.dor_report.overall_passed:
            session, _pub = self.publish_session(
                session.id,
                queue_label=queue_label,
                adr_mode=adr_mode or "inline_with_stories",
                dry_run=False,
            )
        return session

    # ------------------------------------------------------------------
    # Stage 3: Clarify Ambiguities (Grill Me for New Features / Arch Refiner) & ADR Gate
    # ------------------------------------------------------------------

    @staticmethod
    def _synthesize_grill_summary(session: RefinementSession, exchanges: list[GrillExchange]) -> str:
        if exchanges:
            bullets = "\n".join(
                f"- **{ex.branch or ex.question.title}:** {ex.answer_summary}" for ex in exchanges
            )
            return (
                f"Shared understanding locked for **{session.title}** "
                f"({len(exchanges)} decision(s)):\n{bullets}"
            )
        return f"Proceeding with grounded requirements for **{session.title}**."

    @staticmethod
    def _ensure_fallback_adr(session: RefinementSession, exchanges: list[GrillExchange]) -> ADRProposal:
        adr_req = bool(
            session.adr_policy == "adr_pr_first"
            or (
                session.adr_policy == "auto"
                and session.grounding
                and session.grounding.adr_assessment.recommended
            )
        )
        if not adr_req:
            return ADRProposal()
        adr_path = (
            session.grounding.adr_assessment.suggested_adr_path
            if (session.grounding and session.grounding.adr_assessment.suggested_adr_path)
            else "docs/adr/ADR-0001-design.md"
        )
        bullets = "\n".join(
            f"- **{ex.branch or ex.question.title}:** {ex.answer_summary}" for ex in exchanges
        )
        return ADRProposal(
            required=True,
            path=adr_path,
            title=f"ADR: {session.title}",
            markdown=(
                f"# ADR: {session.title}\n\n"
                "## Status\nProposed (Design-Only ADR)\n\n"
                "## Locked Contracts (from Grill Me Interview)\n"
                f"{bullets or '- See Stage 3 inline technical decisions.'}\n"
            ),
        )

    def _run_grill_turn(
        self,
        *,
        session: RefinementSession,
        turn_number: int,
        exchanges: list[GrillExchange],
        resolved_branches: list[str],
        remaining_branches: list[str],
        repo_path: Path | None,
        repo_ctx: RepoRefinementContext | None,
        follow_up_topic: str = "",
        on_event: EventCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[GrillTurnResponse, str]:
        if self._effective_provider_name(session.provider) == "mock":
            resp = _demo_grill_turn(
                session,
                turn=turn_number,
                exchanges=exchanges,
                follow_up_topic=follow_up_topic,
            )
            session.total_usage = _add_usage(
                session.total_usage,
                TokenUsage(prompt_tokens=2100, completion_tokens=550, estimated_cost_usd=0.025),
            )
            skill_used = (
                f"vibefab-grill-me+{repo_ctx.grill_skill.name}"
                if (repo_ctx and repo_ctx.grill_skill)
                else "vibefab-grill-me"
            )
            return resp, skill_used

        task_body = _build_grill_task_body(
            session,
            exchanges,
            resolved_branches,
            remaining_branches,
            follow_up_topic=follow_up_topic,
        )
        res = self._invoke_frontier(
            session=session,
            stage="clarifying",
            core_skill_name="vibefab-grill-me",
            task_body=task_body,
            json_schema=GrillTurnResponse.model_json_schema(),
            required_keys=("interview_complete",),
            repo_path=repo_path,
            repo_context=repo_ctx,
            resume_session=True,
            on_event=on_event,
            cancel_event=cancel_event,
        )
        resp = GrillTurnResponse.model_validate(res.payload)
        _preselect_card_default(resp.current_question)
        return resp, res.skill_used or "vibefab-grill-me"

    def run_clarify(
        self,
        session_id: str,
        *,
        on_event: EventCallback | None = None,
    ) -> RefinementSession:
        session, cancel_ev = self._begin_stage(session_id, "clarifying")
        try:
            repo_path, repo_ctx = self._load_repo_context(session)
            if session.grill_enabled:
                turn_resp, skill_used = self._run_grill_turn(
                    session=session,
                    turn_number=1,
                    exchanges=[],
                    resolved_branches=[],
                    remaining_branches=[],
                    repo_path=repo_path,
                    repo_ctx=repo_ctx,
                    on_event=on_event,
                    cancel_event=cancel_ev,
                )
                completed = bool(turn_resp.interview_complete or turn_resp.current_question is None)
                branch = (
                    ""
                    if completed
                    else (
                        turn_resp.current_branch
                        or (turn_resp.current_question.category if turn_resp.current_question else "")
                    )
                )
                summary = turn_resp.shared_understanding_summary.strip()
                if completed and not summary:
                    summary = self._synthesize_grill_summary(session, [])
                grill_state = GrillInterviewState(
                    active=True,
                    completed=completed,
                    wrapped_up_early=False,
                    turn_count=0 if completed else 1,
                    current_branch=branch,
                    current_question=None if completed else turn_resp.current_question,
                    current_codebase_context="" if completed else turn_resp.codebase_context,
                    resolved_branches=list(turn_resp.resolved_branches),
                    remaining_branches=list(turn_resp.remaining_branches),
                    exchanges=[],
                    shared_understanding_summary=summary,
                    skill_used=skill_used,
                )
                plan = RefinementPlan(
                    needs_human_input=not completed,
                    decision_cards=[],
                    inline_technical_decisions=list(turn_resp.inline_technical_decisions),
                    adr_proposal=turn_resp.adr_proposal,
                    grill=grill_state,
                )
                session.activities.append(
                    {
                        "stage": "clarifying",
                        "kind": "tool",
                        "label": (
                            f"{skill_used} reached shared understanding immediately"
                            if completed
                            else f"{skill_used} asked Question 1 ({branch or 'Design Tree'})"
                        ),
                        "status": "ok",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
            elif self._effective_provider_name(session.provider) == "mock":
                plan = _demo_refinement(session)
                session.total_usage = _add_usage(
                    session.total_usage,
                    TokenUsage(prompt_tokens=4100, completion_tokens=1150, estimated_cost_usd=0.05),
                )
                session.activities.append(
                    {
                        "stage": "clarifying",
                        "kind": "tool",
                        "label": f"vibefab-arch-refiner generated {len(plan.decision_cards)} Decision Cards",
                        "status": "ok",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
            else:
                prior_history = self._build_prior_run_history_markdown(session)
                task_body = (
                    f"## Initiative & Grounding Context\n"
                    f"- **Title:** {session.title}\n"
                    f"- **ADR Policy:** `{session.adr_policy}`\n\n"
                    f"### Raw Requirements\n{session.raw_input}\n"
                    f"{prior_history}\n"
                    f"### Grounding Report\n"
                    f"```json\n{json.dumps(session.grounding.model_dump() if session.grounding else {}, indent=2)}\n```\n"
                )
                res = self._invoke_frontier(
                    session=session,
                    stage="clarifying",
                    core_skill_name="vibefab-arch-refiner",
                    task_body=task_body,
                    json_schema=RefinementPlan.model_json_schema(),
                    required_keys=("decision_cards",),
                    repo_path=repo_path,
                    repo_context=repo_ctx,
                    resume_session=True,
                    on_event=on_event,
                    cancel_event=cancel_ev,
                )
                plan = RefinementPlan.model_validate(res.payload)
                # Pre-select recommended option on each card for smooth UX
                for card in plan.decision_cards:
                    _preselect_card_default(card)

            session.refinement = plan
            session.stage = "clarifying"
            return self._finish_stage(session)
        except Exception as exc:  # noqa: BLE001
            self._finish_stage(session, error=str(exc))
            raise

    def answer_grill_question(
        self,
        session_id: str,
        *,
        selected_option_id: str | None = None,
        custom_answer: str = "",
        finish_early: bool = False,
        on_event: EventCallback | None = None,
    ) -> RefinementSession:
        """Record the user's answer to the active Grill Me question and advance down the design tree."""
        session, cancel_ev = self._begin_stage(session_id, "clarifying")
        try:
            if (
                session.refinement is None
                or session.refinement.grill is None
                or not session.refinement.grill.active
            ):
                raise ValueError(
                    "Session does not have an active Grill Me interview; run Stage 3 first."
                )

            grill = session.refinement.grill
            had_pending_question = grill.current_question is not None

            if grill.current_question is not None:
                answered_card = grill.current_question.model_copy(deep=True)
                if selected_option_id is not None:
                    answered_card.selected_option_id = selected_option_id or None
                elif not custom_answer.strip():
                    _preselect_card_default(answered_card)
                answered_card.custom_answer = custom_answer.strip()
                answer_summary = _format_answer_summary(answered_card)
                branch = grill.current_branch or answered_card.category or f"Question {len(grill.exchanges) + 1}"

                grill.exchanges.append(
                    GrillExchange(
                        turn=max(1, grill.turn_count or (len(grill.exchanges) + 1)),
                        branch=branch,
                        question=answered_card,
                        codebase_context=grill.current_codebase_context,
                        answer_summary=answer_summary,
                        answered_at=datetime.now(UTC).isoformat(),
                    )
                )

                # Mirror every locked Grill Me decision into decision_cards for Stage 4 & compatibility
                existing_idx = next(
                    (
                        i
                        for i, dc in enumerate(session.refinement.decision_cards)
                        if dc.id == answered_card.id
                    ),
                    None,
                )
                if existing_idx is None:
                    session.refinement.decision_cards.append(answered_card)
                else:
                    session.refinement.decision_cards[existing_idx] = answered_card

                grill.resolved_branches = _merge_unique_str(grill.resolved_branches, [branch])
                grill.remaining_branches = [
                    b for b in grill.remaining_branches if b.strip() != branch.strip()
                ]

            if finish_early:
                grill.completed = True
                grill.wrapped_up_early = True
                grill.current_question = None
                grill.current_branch = ""
                grill.current_codebase_context = ""
                session.refinement.needs_human_input = False
                if not grill.shared_understanding_summary.strip():
                    grill.shared_understanding_summary = self._synthesize_grill_summary(
                        session, grill.exchanges
                    )
                if not session.refinement.adr_proposal.required:
                    fallback_adr = self._ensure_fallback_adr(session, grill.exchanges)
                    if fallback_adr.required:
                        session.refinement.adr_proposal = fallback_adr
                session.activities.append(
                    {
                        "stage": "clarifying",
                        "kind": "tool",
                        "label": f"{grill.skill_used} wrapped up with {len(grill.exchanges)} locked decision(s)",
                        "status": "ok",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                session.stage = "clarifying"
                return self._finish_stage(session)

            follow_up_topic = "" if had_pending_question else custom_answer.strip()
            if not had_pending_question and not follow_up_topic:
                # Nothing pending and no follow-up requested; keep interview completed cleanly.
                grill.completed = True
                session.refinement.needs_human_input = False
                session.stage = "clarifying"
                return self._finish_stage(session)

            repo_path, repo_ctx = self._load_repo_context(session)
            next_turn = len(grill.exchanges) + 1
            turn_resp, skill_used = self._run_grill_turn(
                session=session,
                turn_number=next_turn,
                exchanges=grill.exchanges,
                resolved_branches=grill.resolved_branches,
                remaining_branches=grill.remaining_branches,
                repo_path=repo_path,
                repo_ctx=repo_ctx,
                follow_up_topic=follow_up_topic,
                on_event=on_event,
                cancel_event=cancel_ev,
            )

            completed = bool(turn_resp.interview_complete or turn_resp.current_question is None)
            grill.completed = completed
            grill.wrapped_up_early = False
            grill.skill_used = skill_used
            grill.resolved_branches = _merge_unique_str(
                grill.resolved_branches, turn_resp.resolved_branches
            )
            resolved_set = set(grill.resolved_branches)
            grill.remaining_branches = [
                b.strip()
                for b in turn_resp.remaining_branches
                if b.strip() and b.strip() not in resolved_set
            ]

            if completed:
                grill.current_branch = ""
                grill.current_question = None
                grill.current_codebase_context = ""
                if turn_resp.shared_understanding_summary.strip():
                    grill.shared_understanding_summary = turn_resp.shared_understanding_summary.strip()
                elif not grill.shared_understanding_summary.strip():
                    grill.shared_understanding_summary = self._synthesize_grill_summary(
                        session, grill.exchanges
                    )
            else:
                grill.turn_count = next_turn
                grill.current_branch = (
                    turn_resp.current_branch
                    or (turn_resp.current_question.category if turn_resp.current_question else "")
                )
                grill.current_question = turn_resp.current_question
                grill.current_codebase_context = turn_resp.codebase_context

            session.refinement.inline_technical_decisions = _merge_unique_str(
                session.refinement.inline_technical_decisions,
                turn_resp.inline_technical_decisions,
            )
            if turn_resp.adr_proposal.required or turn_resp.adr_proposal.markdown.strip():
                session.refinement.adr_proposal = turn_resp.adr_proposal
            elif completed and not session.refinement.adr_proposal.required:
                fallback_adr = self._ensure_fallback_adr(session, grill.exchanges)
                if fallback_adr.required:
                    session.refinement.adr_proposal = fallback_adr

            session.refinement.needs_human_input = not completed
            session.activities.append(
                {
                    "stage": "clarifying",
                    "kind": "tool",
                    "label": (
                        f"{skill_used} reached shared understanding after {len(grill.exchanges)} question(s)"
                        if completed
                        else f"{skill_used} asked Question {grill.turn_count} ({grill.current_branch or 'Design Tree'})"
                    ),
                    "status": "ok",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            session.stage = "clarifying"
            return self._finish_stage(session)
        except Exception as exc:  # noqa: BLE001
            self._finish_stage(session, error=str(exc))
            raise

    def submit_decisions(
        self,
        session_id: str,
        *,
        selections: dict[str, str],
        custom_answers: dict[str, str] | None = None,
        adr_mode_selected: str | None = None,
        adr_markdown: str | None = None,
    ) -> RefinementSession:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(f"Refinement session '{session_id}' not found.")
        if session.refinement is not None:
            custom_map = custom_answers or {}
            for card in session.refinement.decision_cards:
                if card.id in selections:
                    card.selected_option_id = selections[card.id]
                if card.id in custom_map:
                    card.custom_answer = custom_map[card.id]
            if adr_markdown is not None:
                session.refinement.adr_proposal.markdown = adr_markdown
        if adr_mode_selected in ("adr_pr_first", "inline_with_stories"):
            session.adr_mode_selected = adr_mode_selected  # type: ignore[assignment]
        return self.store.save_session(session)

    # ------------------------------------------------------------------
    # Stage 4: Slice Epics into Atomic Stories & Live DAG
    # ------------------------------------------------------------------

    def run_slice(
        self,
        session_id: str,
        *,
        on_event: EventCallback | None = None,
    ) -> RefinementSession:
        session, cancel_ev = self._begin_stage(session_id, "slicing")
        try:
            touched = (
                [m.path for m in session.grounding.candidate_modules]
                if session.grounding
                else []
            )
            repo_path, repo_ctx = self._load_repo_context(session, touched_subdirs=touched)

            if self._effective_provider_name(session.provider) == "mock":
                draft = _demo_draft(session)
                session.total_usage = _add_usage(
                    session.total_usage,
                    TokenUsage(prompt_tokens=6200, completion_tokens=2100, estimated_cost_usd=0.07),
                )
                session.activities.append(
                    {
                        "stage": "slicing",
                        "kind": "tool",
                        "label": f"vibefab-story-slicer drafted {len(draft.stories)} atomic stories in DAG",
                        "status": "ok",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
            else:
                grounded_ctx = self._build_grounded_context_markdown(session)
                task_body = (
                    "## Author Concise Human-Readable Story Card(s) & Acyclic DAG\n"
                    f"- **Max Stories:** {self.config.refinement.max_stories_per_epic}\n\n"
                    "### Backlog Intake Quality Rules (Mandatory)\n"
                    "- **Human-Readable Stories Only:** Each Story MUST represent a complete, recognizable "
                    "human feature or capability that leaves `main` wired end-to-end.\n"
                    "- **Concise Contracts, Not Pseudocode:** Target ~25–50 lines per Story (Goal, "
                    "Behavioral/Wire Contract, Key Invariants/Edge Cases, Acceptance Criteria, Verification Command). "
                    "NEVER write line-by-line pseudocode or shatter 1 feature into 'Part 1'/'Part 2' micro-tickets — "
                    "VibeFab's Plan + Multi-Step Build handles internal step decomposition automatically.\n\n"
                    f"{grounded_ctx}\n"
                )
                res = self._invoke_frontier(
                    session=session,
                    stage="slicing",
                    core_skill_name="vibefab-story-slicer",
                    task_body=task_body,
                    json_schema=RefinementDraft.model_json_schema(),
                    required_keys=("stories",),
                    repo_path=repo_path,
                    repo_context=repo_ctx,
                    resume_session=True,
                    on_event=on_event,
                    cancel_event=cancel_ev,
                )
                draft = RefinementDraft.model_validate(res.payload)

            ordered, _ = toposort_draft_stories(draft.stories)
            draft.stories = ordered
            repaired_draft, _repair_notes = repair_draft_deterministically(
                draft,
                grounding=session.grounding,
                repo_context=repo_ctx,
            )
            session.draft = repaired_draft
            # Instant zero-token deterministic structural check right after drafting!
            det_report = run_deterministic_dor_checks(
                draft=repaired_draft,
                grounding=session.grounding,
                repo_path=repo_path,
                repo_context=repo_ctx,
                sanitization_enabled=session.sanitization_enabled,
            )
            session.dor_report = det_report
            if det_report.overall_passed and not self.config.refinement.require_cold_dor_audit:
                session.stage = "ready_to_publish"
            else:
                session.stage = "slicing"
            return self._finish_stage(session)
        except Exception as exc:  # noqa: BLE001
            self._finish_stage(session, error=str(exc))
            raise

    def refine_story(
        self,
        session_id: str,
        story_key: str,
        *,
        action: str,
        instruction: str = "",
        on_event: EventCallback | None = None,
    ) -> RefinementSession:
        """Surgical single-story AI refinement (`tighten_edge_cases`, `split`, `check_collisions`, `custom`)."""
        session, cancel_ev = self._begin_stage(session_id, f"refine:{story_key}")
        try:
            if session.draft is None:
                raise ValueError("No drafted stories to refine yet.")
            target_idx = next(
                (i for i, st in enumerate(session.draft.stories) if st.key == story_key),
                None,
            )
            if target_idx is None:
                raise KeyError(f"Story '{story_key}' not found in draft.")
            target = session.draft.stories[target_idx]
            repo_path, repo_ctx = self._load_repo_context(session, touched_subdirs=target.target_modules)

            if self._effective_provider_name(session.provider) == "mock":
                if action == "tighten_edge_cases":
                    extra = "Transient 408/429/5xx server error -> preserves staged state without rollback; definitive 4xx rolls back deterministically"
                    if extra not in target.adversarial_edge_cases:
                        target.adversarial_edge_cases.append(extra)
                    target.acceptance_criteria = [
                        ac.replace("works well", "passes automated recovery & negative assertions")
                        for ac in target.acceptance_criteria
                    ]
                    if len(target.acceptance_criteria) < 2:
                        target.acceptance_criteria.append(
                            "Negative integration tests assert every adversarial edge case and exact error code"
                        )
                elif action == "split":
                    new_key = f"{target.key}b"
                    part_b = target.model_copy(deep=True)
                    part_b.key = new_key
                    part_b.title = f"{target.title} — Part 2 (Negative Tests & Hardening)"
                    part_b.depends_on_keys = [target.key]
                    target.title = f"{target.title} — Part 1 (Core Implementation)"
                    session.draft.stories.insert(target_idx + 1, part_b)
                elif action == "check_collisions":
                    if session.grounding:
                        for col in session.grounding.open_pr_collisions:
                            if col.severity == "direct" and col.issue_number and col.issue_number not in target.depends_on_issues:
                                target.depends_on_issues.append(col.issue_number)
                elif instruction.strip():
                    target.invariants.append(f"PO note: {instruction.strip()}")
                session.activities.append(
                    {
                        "stage": "slicing",
                        "kind": "tool",
                        "label": f"Refined {story_key} ({action})",
                        "status": "ok",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
            else:
                original_draft = session.draft.model_copy(deep=True)
                pre_det = run_deterministic_dor_checks(
                    draft=original_draft,
                    grounding=session.grounding,
                    repo_path=repo_path,
                    repo_context=repo_ctx,
                    sanitization_enabled=session.sanitization_enabled,
                )
                grounded_ctx = self._build_grounded_context_markdown(session)
                sibling_stories = [st for st in original_draft.stories if st.key != story_key]
                sibling_keys = {st.key for st in sibling_stories}

                if action == "split":
                    task_body = (
                        f"## Story Split Refinement (`split` on `{story_key}`)\n"
                        f"Instruction: {instruction or action}\n\n"
                        f"{grounded_ctx}\n\n"
                        f"### Protected Sibling Stories (Keep Unchanged Except `depends_on_keys`)\n"
                        f"Keys: {json.dumps(sorted(sibling_keys))}\n\n"
                        f"### Current Draft\n```json\n{json.dumps(original_draft.model_dump(), indent=2)}\n```\n\n"
                        "Return the updated `RefinementDraft` JSON splitting ONLY `"
                        f"{story_key}` cleanly and updating downstream `depends_on_keys` where needed. "
                        "Keep all sibling stories unchanged and preserve all required fields "
                        "(`frozen_boundaries`, `verification_commands`, `labels`, `depends_on_issues`, `epic`)."
                    )
                    res = self._invoke_frontier(
                        session=session,
                        stage=f"refine:{story_key}",
                        core_skill_name="vibefab-story-slicer",
                        task_body=task_body,
                        json_schema=RefinementDraft.model_json_schema(),
                        required_keys=("stories",),
                        repo_path=repo_path,
                        repo_context=repo_ctx,
                        resume_session=True,
                        on_event=on_event,
                        cancel_event=cancel_ev,
                    )
                    candidate = _preserve_draft_metadata(
                        original_draft,
                        RefinementDraft.model_validate(res.payload),
                        grounding=session.grounding,
                    )
                    ordered, _ = toposort_draft_stories(candidate.stories)
                    candidate.stories = ordered
                    post_det = run_deterministic_dor_checks(
                        draft=candidate,
                        grounding=session.grounding,
                        repo_path=repo_path,
                        repo_context=repo_ctx,
                        sanitization_enabled=session.sanitization_enabled,
                    )
                    protected_regs, _ = _detect_deterministic_regressions(
                        pre_det, post_det, protected_keys=sibling_keys
                    )
                    if protected_regs:
                        orig_by_key = {st.key: st for st in original_draft.stories}
                        non_dag_reg_keys = {k for k, gid, _ in protected_regs if gid != 2}
                        if non_dag_reg_keys:
                            restored_stories: list[DraftStory] = []
                            for st in candidate.stories:
                                if st.key in non_dag_reg_keys and st.key in orig_by_key:
                                    preserved = orig_by_key[st.key].model_copy(deep=True)
                                    preserved.depends_on_keys = list(st.depends_on_keys)
                                    restored_stories.append(preserved)
                                else:
                                    restored_stories.append(st)
                            candidate.stories = restored_stories
                        reg_summary = "; ".join(f"{k} G{gid}: {ev}" for k, gid, ev in protected_regs[:4])
                        logger.warning("refine_story(%s, split) detected sibling regressions: %s", story_key, reg_summary)
                        session.activities.append(
                            {
                                "stage": f"refine:{story_key}",
                                "kind": "check",
                                "label": f"Guarded sibling regression during split: {reg_summary[:180]}",
                                "status": "warn",
                                "timestamp": datetime.now(UTC).isoformat(),
                            }
                        )
                    session.draft = candidate
                else:
                    sibling_block = (
                        f"### Read-Only Sibling Stories (DO NOT MODIFY OR RETURN)\n"
                        f"{_format_readonly_stories_summary(sibling_stories)}\n\n"
                        if sibling_stories
                        else ""
                    )
                    task_body = (
                        f"## Surgical Story Refinement (`{action}` on `{story_key}`)\n"
                        f"Instruction: {instruction or action}\n\n"
                        f"{grounded_ctx}\n\n"
                        f"{sibling_block}"
                        f"### Target Story To Patch (`{story_key}`)\n"
                        f"```json\n{json.dumps(target.model_dump(), indent=2)}\n```\n\n"
                        "Return ONLY a compact `AutoFixPatch` JSON containing the single updated story `"
                        f"{story_key}` in `patched_stories` (set `epic` to `null`). "
                        "Sibling stories are preserved byte-for-byte in Python and MUST NOT be modified. "
                        "Preserve all required fields (`frozen_boundaries`, `verification_commands`, `labels`, `depends_on_keys`, `depends_on_issues`)."
                    )
                    res = self._invoke_frontier(
                        session=session,
                        stage=f"refine:{story_key}",
                        core_skill_name="vibefab-story-slicer",
                        task_body=task_body,
                        json_schema=AutoFixPatch.model_json_schema(),
                        required_keys=("patched_stories",),
                        repo_path=repo_path,
                        repo_context=repo_ctx,
                        resume_session=True,
                        on_event=on_event,
                        cancel_event=cancel_ev,
                    )
                    patch = AutoFixPatch.model_validate(res.payload)
                    patched_by_key = {st.key: st for st in patch.patched_stories}
                    patched_target = patched_by_key.get(story_key)
                    if patched_target is None and len(patch.patched_stories) == 1:
                        only_story = patch.patched_stories[0].model_copy(deep=True)
                        only_story.key = story_key
                        patched_target = only_story

                    merged_stories: list[DraftStory] = []
                    for orig in original_draft.stories:
                        if orig.key == story_key and patched_target is not None:
                            merged_stories.append(
                                _preserve_story_metadata(orig, patched_target, failing_gate_ids=set())
                            )
                        else:
                            merged_stories.append(orig.model_copy(deep=True))

                    session.draft = RefinementDraft(
                        epic=_preserve_epic_metadata(original_draft.epic, patch.epic),
                        stories=merged_stories,
                        rationale=original_draft.rationale,
                    )

            ordered, _ = toposort_draft_stories(session.draft.stories)
            session.draft.stories = ordered
            session.dor_report = run_deterministic_dor_checks(
                draft=session.draft,
                grounding=session.grounding,
                repo_path=repo_path,
                repo_context=repo_ctx,
                sanitization_enabled=session.sanitization_enabled,
            )
            return self._finish_stage(session)
        except Exception as exc:  # noqa: BLE001
            self._finish_stage(session, error=str(exc))
            raise

    # ------------------------------------------------------------------
    # Stage 5: Hybrid 10-Point DoR Audit (Deterministic + Cold Auditor)
    # ------------------------------------------------------------------

    def run_dor_audit(
        self,
        session_id: str,
        *,
        on_event: EventCallback | None = None,
    ) -> RefinementSession:
        session, cancel_ev = self._begin_stage(session_id, "dor_audit")
        try:
            if session.draft is None or not session.draft.stories:
                raise ValueError("Cannot run DoR audit before stories are drafted.")
            repo_path, repo_ctx = self._load_repo_context(session)
            det_report = run_deterministic_dor_checks(
                draft=session.draft,
                grounding=session.grounding,
                repo_path=repo_path,
                repo_context=repo_ctx,
                sanitization_enabled=session.sanitization_enabled,
            )

            auditor_report: DoRAuditReport | None = None
            if self._effective_provider_name(session.provider) == "mock":
                # Mirror deterministic checks with cold-context auditor phrasing
                auditor_stories: list[StoryDoRReport] = []
                for ds in det_report.stories:
                    gates = [
                        DoRGateResult(
                            gate_id=g.gate_id,
                            status=g.status,
                            source="auditor",
                            evidence=g.evidence,
                            fix_hint=g.fix_hint,
                        )
                        for g in ds.gates
                    ]
                    auditor_stories.append(
                        StoryDoRReport(story_key=ds.story_key, passed=ds.passed, gates=gates)
                    )
                auditor_report = DoRAuditReport(
                    overall_passed=det_report.overall_passed,
                    failing_gate_count=det_report.failing_gate_count,
                    warning_gate_count=det_report.warning_gate_count,
                    stories=auditor_stories,
                    sanitization=det_report.sanitization,
                    summary=(
                        "Cold-context 10-point DoR audit passed on all stories."
                        if det_report.overall_passed
                        else f"Cold-context DoR audit found {det_report.failing_gate_count} blocking gate failure(s)."
                    ),
                    auditor_model="mock-frontier (cold)",
                )
                session.total_usage = _add_usage(
                    session.total_usage,
                    TokenUsage(prompt_tokens=2900, completion_tokens=900, estimated_cost_usd=0.03),
                )
            else:
                grounded_ctx = self._build_grounded_context_markdown(session)
                prior_autofix_section = ""
                if session.dor_fix_history:
                    history_bullets = "\n".join(
                        f"- {entry}" for entry in session.dor_fix_history[-5:]
                    )
                    prior_autofix_section = (
                        "\n### Prior Auto-Fix Context\n"
                        "The following DoR auto-fix round(s) were just applied to address previously failing gates:\n"
                        f"{history_bullets}\n\n"
                        "**Cold Verification Guidance:**\n"
                        "1. Verify every previously failing gate listed above is genuinely resolved in the updated draft.\n"
                        "2. Fail ONLY concrete, blocking defects — do not request stylistic rewrites or ping-pong on gates that already satisfy the 10-point DoR checklist.\n"
                    )
                task_body = (
                    "## Cold-Context 10-Point Definition-of-Ready Audit\n"
                    "Evaluate every Story independently across gates 1..10.\n"
                    "Respect all choices in **Locked Human & Architectural Decisions** (Decision Cards, Inline Technical Decisions, and Grill Me Q&A) as already settled by the user — do NOT flag locked user decisions as Gate 3 ambiguities.\n\n"
                    f"{grounded_ctx}\n"
                    f"{prior_autofix_section}\n"
                    f"### Drafted Epic & Stories\n```json\n{json.dumps(session.draft.model_dump(), indent=2)}\n```\n\n"
                    f"### Deterministic Pre-Check Findings\n```json\n{json.dumps(det_report.model_dump(), indent=2)}\n```\n"
                )
                # Deliberately cold context (`resume_session=False`) for unbiased verification!
                res = self._invoke_frontier(
                    session=session,
                    stage="dor_audit",
                    core_skill_name="vibefab-dor-auditor",
                    task_body=task_body,
                    json_schema=DoRAuditReport.model_json_schema(),
                    required_keys=("stories",),
                    repo_path=repo_path,
                    repo_context=repo_ctx,
                    resume_session=False,
                    model_override=self.config.refinement.auditor_model or session.model,
                    effort_override=self.config.refinement.auditor_effort or session.effort,
                    on_event=on_event,
                    cancel_event=cancel_ev,
                )
                auditor_report = DoRAuditReport.model_validate(res.payload)
                auditor_report.auditor_model = res.model

            merged = merge_dor_reports(det_report, auditor_report)
            session.dor_report = merged
            session.stage = "ready_to_publish" if merged.overall_passed else "dor_audit"
            session.activities.append(
                {
                    "stage": "dor_audit",
                    "kind": "check",
                    "label": (
                        "10-Point DoR Gate: PASS (all stories execution-ready)"
                        if merged.overall_passed
                        else f"10-Point DoR Gate: {merged.failing_gate_count} failing gate(s)"
                    ),
                    "status": "ok" if merged.overall_passed else "warn",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            return self._finish_stage(session)
        except Exception as exc:  # noqa: BLE001
            self._finish_stage(session, error=str(exc))
            raise

    def run_auto_fix_dor(
        self,
        session_id: str,
        *,
        on_event: EventCallback | None = None,
    ) -> RefinementSession:
        """Repair blocking failing DoR gates surgically while preserving passing stories, then re-audit."""
        session, cancel_ev = self._begin_stage(session_id, "auto_fix_dor")
        try:
            if session.draft is None:
                raise ValueError("No drafted stories to auto-fix.")
            repo_path, repo_ctx = self._load_repo_context(session)
            original_draft = session.draft.model_copy(deep=True)
            pre_det = run_deterministic_dor_checks(
                draft=original_draft,
                grounding=session.grounding,
                repo_path=repo_path,
                repo_context=repo_ctx,
                sanitization_enabled=session.sanitization_enabled,
            )
            current_dor = session.dor_report or pre_det

            # Target ONLY blocking "fail" gates — never churn passing stories over advisory "warn" gates.
            failing_gates_by_key: dict[str, list[DoRGateResult]] = {}
            for sr in current_dor.stories:
                fails = [g for g in sr.gates if g.status == "fail"]
                if fails:
                    failing_gates_by_key[sr.story_key] = fails

            failing_story_keys = [st.key for st in original_draft.stories if st.key in failing_gates_by_key]
            passing_story_keys = [st.key for st in original_draft.stories if st.key not in failing_gates_by_key]
            failing_set = set(failing_story_keys)
            passing_set = set(passing_story_keys)
            epic_sanitization_failed = any(
                f.story_key == "EPIC" for f in current_dor.sanitization.findings
            )

            if not failing_story_keys and not epic_sanitization_failed:
                session.activities.append(
                    {
                        "stage": "auto_fix_dor",
                        "kind": "check",
                        "label": "No blocking DoR failures to auto-fix; re-verifying draft.",
                        "status": "ok",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                self._finish_stage(session)
                return self.run_dor_audit(session_id, on_event=on_event)

            _, pre_dag_error = toposort_draft_stories(original_draft.stories)
            needs_restructure = pre_dag_error is not None or any(
                g.gate_id in _RESTRUCTURE_GATE_IDS
                for fails in failing_gates_by_key.values()
                for g in fails
            )
            round_num = len(session.dor_fix_history) + 1
            repaired_targets_desc = ", ".join(
                f"{key} [gates {', '.join(str(g.gate_id) for g in failing_gates_by_key[key])}]"
                for key in failing_story_keys
            ) or "EPIC [gate 10]"

            if self._effective_provider_name(session.provider) == "mock":
                verify_cmds = (
                    list(session.grounding.verification_commands.values())
                    if (session.grounding and session.grounding.verification_commands)
                    else ["ruff check .", "pytest -q"]
                )
                frozen = (
                    [f.path for f in session.grounding.frozen_boundaries]
                    if (session.grounding and session.grounding.frozen_boundaries)
                    else [".github/workflows/**"]
                )
                for st in session.draft.stories:
                    if st.key not in failing_set:
                        continue
                    if not st.title.startswith("[Story]"):
                        st.title = f"[Story] {st.title}"
                    if "story" not in {lbl.lower() for lbl in st.labels}:
                        st.labels.insert(0, "story")
                    if not st.frozen_boundaries:
                        st.frozen_boundaries = list(frozen)
                    if not st.contract_spec.strip():
                        st.contract_spec = "Strict request/response schema with deterministic 4xx/409 error codes."
                    while len(st.adversarial_edge_cases) < 3:
                        defaults = [
                            "Transient 408/429/5xx response -> preserves staged state without rollback; definitive 4xx rolls back deterministically",
                            "Concurrent race / CAS conflict -> deterministic winner, clean 409 for loser, zero deadlocks",
                            "Boundary / malformed input (0-length, oversized DoS, invalid UTF-8) -> rejected fail-closed with 400",
                        ]
                        st.adversarial_edge_cases.append(defaults[len(st.adversarial_edge_cases) % len(defaults)])
                    st.acceptance_criteria = [
                        ac.replace("works well", "passes deterministic automated integration assertions")
                        .replace("clean UI", "passes layout & accessibility component tests")
                        for ac in st.acceptance_criteria
                    ]
                    if len(st.acceptance_criteria) < 2:
                        st.acceptance_criteria.append(
                            "Every adversarial edge case above has a dedicated negative test asserting the exact error code/status"
                        )
                    if not st.verification_commands:
                        st.verification_commands = list(verify_cmds)
                    joined_cmd = " && ".join(st.verification_commands)
                    if not any(st.verification_commands[0] in ac for ac in st.acceptance_criteria):
                        st.acceptance_criteria.append(
                            f"Zero diffs to frozen boundaries; `{joined_cmd}` pass with 0 warnings"
                        )
                changelog = (
                    f"Round {round_num} (mock-surgical): Repaired {repaired_targets_desc}; "
                    f"preserved passing stories verbatim [{', '.join(passing_story_keys) or 'none'}]."
                )
                session.dor_fix_history.append(changelog)
                session.activities.append(
                    {
                        "stage": "auto_fix_dor",
                        "kind": "tool",
                        "label": changelog[:200],
                        "status": "ok",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
            else:
                failing_summary = [
                    {
                        "story_key": key,
                        "failing_gates": [g.model_dump() for g in failing_gates_by_key[key]],
                    }
                    for key in failing_story_keys
                ]
                grounded_ctx = self._build_grounded_context_markdown(session)
                failing_gate_ids_by_key: dict[str, set[int]] = {
                    key: {g.gate_id for g in gates} for key, gates in failing_gates_by_key.items()
                }
                fix_notes: list[str] = []

                if not needs_restructure:
                    # Surgical mode: ask LLM for ONLY patched failing stories; keep passing stories byte-for-byte intact.
                    passing_stories = [st for st in original_draft.stories if st.key in passing_set]
                    failing_stories = [st for st in original_draft.stories if st.key in failing_set]
                    passing_block = (
                        "### Passing Stories (READ-ONLY CONTEXT — DO NOT MODIFY OR RETURN)\n"
                        f"These stories already passed all blocking DoR gates and are preserved verbatim in Python: "
                        f"{json.dumps(passing_story_keys)}\n"
                        f"{_format_readonly_stories_summary(passing_stories)}\n\n"
                        if passing_stories
                        else ""
                    )
                    epic_block = (
                        f"### Current Epic (Sanitization Required — Return Sanitized `epic`)\n"
                        f"```json\n{json.dumps(original_draft.epic.model_dump(), indent=2)}\n```\n\n"
                        if epic_sanitization_failed
                        else ""
                    )
                    epic_instruction = (
                        "Update `epic` to remove forbidden sanitization matches while preserving its metadata."
                        if epic_sanitization_failed
                        else "Set `epic` to `null` (the existing Epic is preserved automatically)."
                    )
                    task_body = (
                        "## Auto-Fix Failing 10-Point DoR Gates (Surgical Mode)\n"
                        "Repair ONLY the blocking `fail` gates below for the failing stories listed.\n"
                        f"{grounded_ctx}\n\n"
                        f"### Blocking Failing Gates (`status == \"fail\"` Only)\n"
                        f"```json\n{json.dumps(failing_summary, indent=2)}\n```\n\n"
                        f"{passing_block}"
                        f"{epic_block}"
                        f"### Failing Stories To Patch ({json.dumps(failing_story_keys)})\n"
                        f"```json\n{json.dumps([st.model_dump() for st in failing_stories], indent=2)}\n```\n\n"
                        "Return ONLY a compact `AutoFixPatch` JSON with:\n"
                        f"- `patched_stories`: ONLY the patched versions of {json.dumps(failing_story_keys)} "
                        "(do NOT return passing stories; keep all existing required fields such as "
                        "`frozen_boundaries`, `verification_commands`, `labels`, `depends_on_keys`, `depends_on_issues`).\n"
                        f"- `epic`: {epic_instruction}\n"
                        "- `fix_notes`: concise 1-line summary of each repaired gate.\n"
                    )
                    res = self._invoke_frontier(
                        session=session,
                        stage="auto_fix_dor",
                        core_skill_name="vibefab-story-slicer",
                        task_body=task_body,
                        json_schema=AutoFixPatch.model_json_schema(),
                        required_keys=("patched_stories",),
                        repo_path=repo_path,
                        repo_context=repo_ctx,
                        resume_session=True,
                        on_event=on_event,
                        cancel_event=cancel_ev,
                    )
                    patch = AutoFixPatch.model_validate(res.payload)
                    fix_notes = [n.strip() for n in patch.fix_notes if n.strip()][:6]
                    patched_by_key = {st.key: st for st in patch.patched_stories}

                    merged_stories: list[DraftStory] = []
                    missing_patched: list[str] = []
                    for orig in original_draft.stories:
                        if orig.key in passing_set:
                            # Byte-for-byte preservation of passing stories.
                            merged_stories.append(orig.model_copy(deep=True))
                        elif orig.key in patched_by_key:
                            merged_stories.append(
                                _preserve_story_metadata(
                                    orig,
                                    patched_by_key[orig.key],
                                    failing_gate_ids=failing_gate_ids_by_key.get(orig.key, set()),
                                )
                            )
                        else:
                            missing_patched.append(orig.key)
                            merged_stories.append(orig.model_copy(deep=True))

                    if missing_patched:
                        logger.warning(
                            "Surgical DoR auto-fix omitted failing story keys %s; kept originals.",
                            missing_patched,
                        )
                        session.activities.append(
                            {
                                "stage": "auto_fix_dor",
                                "kind": "check",
                                "label": f"Auto-fix patch omitted failing stories: {', '.join(missing_patched)}",
                                "status": "warn",
                                "timestamp": datetime.now(UTC).isoformat(),
                            }
                        )

                    candidate_draft = RefinementDraft(
                        epic=(
                            _preserve_epic_metadata(
                                original_draft.epic,
                                patch.epic,
                                epic_sanitization_failed=epic_sanitization_failed,
                            )
                            if (
                                patch.epic is not None
                                and (
                                    epic_sanitization_failed
                                    or any(10 in gids for gids in failing_gate_ids_by_key.values())
                                )
                            )
                            else original_draft.epic.model_copy(deep=True)
                        ),
                        stories=merged_stories,
                        rationale=original_draft.rationale,
                    )
                    fix_mode_label = "surgical"
                else:
                    # Restructure mode: Gate 1 (PR Size / Split) or Gate 2 (DAG Deps) failed.
                    task_body = (
                        "## Auto-Fix Failing 10-Point DoR Gates (Restructure / Split Mode)\n"
                        "A PR-size/split (Gate 1) or DAG dependency (Gate 2) blocking failure requires restructuring.\n"
                        "Split or rewire the failing story/stories cleanly, while keeping all passing stories "
                        f"({json.dumps(passing_story_keys)}) unchanged EXCEPT updating their `depends_on_keys` "
                        "if an upstream dependency was split.\n"
                        "Preserve all required fields (`frozen_boundaries`, `verification_commands`, `labels`, "
                        "`depends_on_issues`, `contract_spec`, `adversarial_edge_cases`, `acceptance_criteria`, and `epic`) "
                        "across every story.\n\n"
                        f"{grounded_ctx}\n\n"
                        f"### Blocking Failing Gates (`status == \"fail\"` Only)\n"
                        f"```json\n{json.dumps(failing_summary, indent=2)}\n```\n\n"
                        f"### Current Draft\n```json\n{json.dumps(original_draft.model_dump(), indent=2)}\n```\n"
                    )
                    res = self._invoke_frontier(
                        session=session,
                        stage="auto_fix_dor",
                        core_skill_name="vibefab-story-slicer",
                        task_body=task_body,
                        json_schema=RefinementDraft.model_json_schema(),
                        required_keys=("stories",),
                        repo_path=repo_path,
                        repo_context=repo_ctx,
                        resume_session=True,
                        on_event=on_event,
                        cancel_event=cancel_ev,
                    )
                    candidate_draft = _preserve_draft_metadata(
                        original_draft,
                        RefinementDraft.model_validate(res.payload),
                        grounding=session.grounding,
                        failing_gates_by_key=failing_gate_ids_by_key,
                        epic_sanitization_failed=epic_sanitization_failed,
                    )
                    fix_mode_label = "restructure"

                ordered, _ = toposort_draft_stories(candidate_draft.stories)
                candidate_draft.stories = ordered
                post_det = run_deterministic_dor_checks(
                    draft=candidate_draft,
                    grounding=session.grounding,
                    repo_path=repo_path,
                    repo_context=repo_ctx,
                    sanitization_enabled=session.sanitization_enabled,
                )
                protected_regs, other_regs = _detect_deterministic_regressions(
                    pre_det, post_det, protected_keys=passing_set
                )
                if protected_regs:
                    orig_by_key = {st.key: st for st in original_draft.stories}
                    non_dag_reg_keys = {k for k, gid, _ in protected_regs if gid != 2}
                    if non_dag_reg_keys:
                        restored_list: list[DraftStory] = []
                        for st in candidate_draft.stories:
                            if st.key in non_dag_reg_keys and st.key in orig_by_key:
                                preserved = orig_by_key[st.key].model_copy(deep=True)
                                preserved.depends_on_keys = list(st.depends_on_keys)
                                restored_list.append(preserved)
                            else:
                                restored_list.append(st)
                        candidate_draft.stories, _ = toposort_draft_stories(restored_list)
                        post_det = run_deterministic_dor_checks(
                            draft=candidate_draft,
                            grounding=session.grounding,
                            repo_path=repo_path,
                            repo_context=repo_ctx,
                            sanitization_enabled=session.sanitization_enabled,
                        )
                    reg_summary = "; ".join(f"{k} G{gid}: {ev}" for k, gid, ev in protected_regs[:4])
                    logger.warning(
                        "DoR auto-fix (%s) detected deterministic regressions on passing stories: %s",
                        fix_mode_label,
                        reg_summary,
                    )
                    session.activities.append(
                        {
                            "stage": "auto_fix_dor",
                            "kind": "check",
                            "label": f"Deterministic regression guard ({fix_mode_label}): {reg_summary[:180]}",
                            "status": "warn",
                            "timestamp": datetime.now(UTC).isoformat(),
                        }
                    )
                if other_regs:
                    other_summary = "; ".join(f"{k} G{gid}: {ev}" for k, gid, ev in other_regs[:4])
                    logger.warning(
                        "DoR auto-fix (%s) introduced deterministic regressions on patched stories: %s",
                        fix_mode_label,
                        other_summary,
                    )
                    session.activities.append(
                        {
                            "stage": "auto_fix_dor",
                            "kind": "check",
                            "label": f"Deterministic regression warning: {other_summary[:180]}",
                            "status": "warn",
                            "timestamp": datetime.now(UTC).isoformat(),
                        }
                    )

                session.draft = candidate_draft
                notes_suffix = f" Notes: {'; '.join(fix_notes)}" if fix_notes else ""
                changelog = (
                    f"Round {round_num} ({fix_mode_label}): Repaired {repaired_targets_desc}; "
                    f"preserved passing stories [{', '.join(passing_story_keys) or 'none'}]."
                    f"{notes_suffix}"
                )
                session.dor_fix_history.append(changelog[:600])
                session.activities.append(
                    {
                        "stage": "auto_fix_dor",
                        "kind": "tool",
                        "label": changelog[:200],
                        "status": "ok",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )

            self._finish_stage(session)
            return self.run_dor_audit(session_id, on_event=on_event)
        except Exception as exc:  # noqa: BLE001
            self._finish_stage(session, error=str(exc))
            raise

    # ------------------------------------------------------------------
    # Stage 6: Atomic GitHub Publish & Dry-Run Preview
    # ------------------------------------------------------------------

    def publish_session(
        self,
        session_id: str,
        *,
        queue_label: str | None = None,
        adr_mode: str | None = None,
        dry_run: bool = False,
        allow_dor_override: bool = False,
    ) -> tuple[RefinementSession, PublishResult]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(f"Refinement session '{session_id}' not found.")
        eff_queue = queue_label or self.config.refinement.default_queue_label
        eff_adr_mode = adr_mode or session.adr_mode_selected

        if not dry_run and (session.draft is None or not session.draft.stories):
            raise ValueError("Cannot publish: session has no drafted stories.")

        if (
            not dry_run
            and eff_queue == StatusLabel.READY.value
            and not allow_dor_override
        ):
            if self.config.refinement.require_cold_dor_audit:
                auditor = (
                    (session.dor_report.auditor_model or "").strip().lower()
                    if session.dor_report is not None
                    else ""
                )
                has_cold_pass = bool(
                    session.dor_report is not None
                    and session.dor_report.overall_passed
                    and auditor not in ("", "deterministic")
                )
                if not has_cold_pass:
                    raise ValueError(
                        "DoR Gate blocked publishing as `status:ready`: cold Frontier DoR Audit is "
                        "required (`refinement.require_cold_dor_audit=true`). Run DoR Audit first "
                        "(or publish as `status:backlog`)."
                    )
            else:
                # Default fast path: run lightweight deterministic structural checks only (0 Frontier tokens).
                if session.dor_report is None and session.draft is not None:
                    repo_path, repo_ctx = self._load_repo_context(session)
                    session.dor_report = run_deterministic_dor_checks(
                        draft=session.draft,
                        grounding=session.grounding,
                        repo_path=repo_path,
                        repo_context=repo_ctx,
                        sanitization_enabled=session.sanitization_enabled,
                    )
                    self.store.save_session(session)
                if session.dor_report is None or not session.dor_report.overall_passed:
                    raise ValueError(
                        "DoR Gate blocked publishing as `status:ready`: fix failing deterministic "
                        "checks (valid titles, non-empty ACs, acyclic DAG, valid dependencies) "
                        "first, or publish as `status:backlog`."
                    )

        if dry_run:
            plan = build_publish_plan(
                session,
                queue_label=eff_queue,
                adr_mode=eff_adr_mode,
                link_sub_issues=self.config.refinement.link_github_sub_issues,
            )
            return session, plan

        session, _cancel_ev = self._begin_stage(session_id, "publishing")
        try:
            result = publish_refinement_session(
                session,
                self._github_provider(),
                queue_label=eff_queue,
                adr_mode=eff_adr_mode,
                link_sub_issues=self.config.refinement.link_github_sub_issues,
                dry_run=False,
            )
            updated_audits: list[Any] = []
            created_nums = [ref.number for ref in result.story_issues]
            if self.audit_store is not None and created_nums:
                finding_issue_map = (
                    build_finding_issue_map(
                        session.draft.stories,
                        result.story_issues,
                        session.source_audit_finding_ids,
                    )
                    if (session.draft is not None and session.source_audit_finding_ids)
                    else None
                )
                try:
                    updated_audits = self.audit_store.link_system_audit_findings_to_issues(
                        refinement_session_id=session.id,
                        issue_numbers=created_nums,
                        audit_id=session.source_audit_id,
                        finding_ids=session.source_audit_finding_ids or None,
                        finding_issue_map=finding_issue_map or None,
                    )
                except Exception as audit_exc:  # noqa: BLE001
                    logger.warning(
                        "Could not link published issues %s back to system audit for session %s: %s",
                        created_nums,
                        session.id,
                        audit_exc,
                    )
                if updated_audits:
                    primary_audit = updated_audits[0]
                    result.linked_audit_id = primary_audit.audit_id
                    if not session.source_audit_id:
                        session.source_audit_id = primary_audit.audit_id
                    linked_fids = [
                        f.id
                        for f in primary_audit.findings
                        if f.refinement_session_id == session.id
                        or f.id in session.source_audit_finding_ids
                    ]
                    if linked_fids:
                        result.linked_audit_finding_ids = linked_fids
                        if not session.source_audit_finding_ids:
                            session.source_audit_finding_ids = list(linked_fids)

            session.publish_result = result
            session.stage = "published"
            pub_label = (
                f"Published {len(result.story_issues)} stories"
                f"{' (+ Epic)' if result.epic_issue is not None else ''} to {session.repo_full_name}"
            )
            if result.linked_audit_id:
                fids_note = (
                    f" ({', '.join(result.linked_audit_finding_ids)})"
                    if result.linked_audit_finding_ids
                    else ""
                )
                pub_label += f" · linked audit {result.linked_audit_id}{fids_note} -> pending_fix"
            session.activities.append(
                {
                    "stage": "published",
                    "kind": "stage",
                    "label": pub_label,
                    "status": "ok",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            self._finish_stage(session)
            if updated_audits and self._on_system_audit_updated is not None:
                for updated_report in updated_audits:
                    try:
                        self._on_system_audit_updated(updated_report)
                    except Exception:  # noqa: BLE001
                        logger.debug("Ignoring on_system_audit_updated callback error", exc_info=True)
            return session, result
        except Exception as exc:  # noqa: BLE001
            self._finish_stage(session, error=str(exc))
            raise

    # ------------------------------------------------------------------
    # Stage 7: Continuous Refinement Loop (Lesson Harvester & Overlay Scaffold)
    # ------------------------------------------------------------------

    def harvest_lessons(
        self,
        audit: AuditStore,
        *,
        repo_full_name: str | None = None,
    ) -> list[RefinementLesson]:
        repo = repo_full_name or self.config.target_repo
        existing = self.store.list_lessons(repo_full_name=repo)
        if self.demo_mode and not existing:
            demo_lessons = [
                RefinementLesson(
                    id=f"les-{uuid.uuid4().hex[:8]}",
                    repo_full_name=repo,
                    title="Unverified Server Create/Update Responses",
                    rule_text="Every client write/create call must explicitly assert HTTP 2xx status and parse the response payload rather than ignoring response codes.",
                    applies_to_globs=["src/**", "crates/**"],
                    adversarial_test_template="Mock server returns 400/500 on create -> client fails closed and surfaces typed error.",
                    evidence_run_ids=["demo-run-01", "demo-run-02"],
                    evidence_summary="Detected across 2 recent Merge gate / review rework cycles.",
                    occurrences=2,
                    status="pending",
                ),
                RefinementLesson(
                    id=f"les-{uuid.uuid4().hex[:8]}",
                    repo_full_name=repo,
                    title="Missing Negative Auth Boundary Tests on New Routes",
                    rule_text="Every Story adding or modifying an HTTP/IPC endpoint must include dedicated negative tests asserting 401/403 fail-closed behavior and `alg: none` / malformed token rejection.",
                    applies_to_globs=["**/routes*", "**/http*", "**/middleware*"],
                    adversarial_test_template="Unauthenticated & forbidden caller requests -> fail closed with 401/403 before mutating state.",
                    evidence_run_ids=["demo-run-03"],
                    evidence_summary="Detected from recent PR #101 review feedback.",
                    occurrences=2,
                    status="pending",
                ),
            ]
            for les in demo_lessons:
                self.store.upsert_lesson(les)
            return self.store.list_lessons(repo_full_name=repo)

        runs = audit.list_runs(limit=30, target_repo=repo)
        problem_runs = [
            r
            for r in runs
            if r.rework_cycles > 0
            or r.final_status in {StatusLabel.NEEDS_HUMAN, StatusLabel.CHANGES_REQUESTED}
        ]
        if not problem_runs:
            return existing

        if self._effective_provider_name() == "mock":
            proposal = RefinementLesson(
                id=f"les-{uuid.uuid4().hex[:8]}",
                repo_full_name=repo,
                title="Require Explicit Negative Tests for Recurring Rework Failures",
                rule_text=f"Add explicit negative tests covering prior failure reason: {problem_runs[0].reason or 'rework cycle finding'}.",
                evidence_run_ids=[r.run_id for r in problem_runs[:3]],
                evidence_summary=f"Harvested from {len(problem_runs)} recent run(s) with rework/escalation.",
                occurrences=len(problem_runs),
                status="pending",
            )
            self.store.upsert_lesson(proposal)
            return self.store.list_lessons(repo_full_name=repo)

        repo_path = self._resolve_repo_path(repo)
        ctx = build_repo_refinement_context(repo_path) if repo_path else RepoRefinementContext(
            repo_root=str(Path.cwd()), target_config=TargetRepoConfig()
        )
        run_briefs = [
            {
                "run_id": r.run_id,
                "issue_number": r.issue_number,
                "issue_title": r.issue_title,
                "final_status": r.final_status.value,
                "rework_cycles": r.rework_cycles,
                "reason": r.reason,
            }
            for r in problem_runs[:15]
        ]
        task_body = (
            f"## Harvest Standing Invariants for `{repo}`\n"
            f"Existing invariants: {json.dumps(ctx.standing_invariants)}\n\n"
            f"Recent runs with rework/rejections/escalations:\n"
            f"```json\n{json.dumps(run_briefs, indent=2)}\n```\n"
        )
        prompt, skill_label = compose_refinement_prompt(
            core_skill_name="vibefab-lesson-harvester",
            repo_context=ctx,
            task_body=task_body,
            json_schema=LessonHarvestReport.model_json_schema(),
        )
        provider_name = self._effective_provider_name()
        provider = self.registry.create(provider_name, self.config.refinement.provider_options(provider_name))
        res = provider.run_turn(
            FrontierTurnRequest(
                prompt=prompt,
                worktree_path=repo_path or Path.cwd(),
                model=self.config.refinement.model,
                effort=self.config.refinement.effort,
                json_schema=LessonHarvestReport.model_json_schema(),
                required_keys=("proposals",),
                skill_name=skill_label,
                repo_name=repo,
                stage="harvest_lessons",
            )
        )
        report = LessonHarvestReport.model_validate(res.payload)
        for prop in report.proposals:
            if not prop.id:
                prop.id = f"les-{uuid.uuid4().hex[:8]}"
            prop.repo_full_name = repo
            self.store.upsert_lesson(prop)
        return self.store.list_lessons(repo_full_name=repo)

    def promote_lesson(
        self,
        lesson_id: str,
        *,
        open_pr: bool = True,
    ) -> RefinementLesson:
        lesson = self.store.get_lesson(lesson_id)
        if lesson is None:
            raise KeyError(f"Lesson '{lesson_id}' not found.")

        pr_url = ""
        if open_pr:
            gh = self._github_provider()
            if hasattr(gh, "create_file_pr"):
                promoted_all = [
                    *self.store.list_lessons(repo_full_name=lesson.repo_full_name, status="promoted"),
                    lesson,
                ]
                lines = [
                    "# Learned Repository Refinement Invariants",
                    "",
                    "_Promoted automatically by VibeFab Refinement Studio Lesson Harvester._",
                    "",
                ]
                seen_ids: set[str] = set()
                for item in promoted_all:
                    if item.id in seen_ids:
                        continue
                    seen_ids.add(item.id)
                    lines.extend(
                        [
                            f"## {item.title}",
                            f"- **Invariant:** {item.rule_text}",
                        ]
                    )
                    if item.adversarial_test_template:
                        lines.append(f"- **Adversarial Test Requirement:** {item.adversarial_test_template}")
                    if item.evidence_summary:
                        lines.append(f"- **Evidence:** {item.evidence_summary}")
                    lines.append("")
                try:
                    pr = gh.create_file_pr(
                        branch_name=f"docs/refinement-invariant-{lesson.id}",
                        base_branch=self.config.default_branch,
                        file_path=lesson.promoted_target,
                        content="\n".join(lines),
                        commit_message=f"docs(refinement): promote invariant '{lesson.title}'",
                        pr_title=f"[Refinement Invariant] {lesson.title}",
                        pr_body=(
                            f"Promotes recurring VibeFab defect lesson into `{lesson.promoted_target}`.\n\n"
                            f"- **Rule:** {lesson.rule_text}\n"
                            f"- **Evidence:** {lesson.evidence_summary}"
                        ),
                    )
                    pr_url = pr.html_url
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Could not open GitHub PR for lesson %s (persisted locally): %s", lesson_id, exc)

        updated = self.store.update_lesson_status(lesson_id, "promoted", promoted_pr_url=pr_url)
        assert updated is not None
        return updated

    def dismiss_lesson(self, lesson_id: str) -> RefinementLesson:
        updated = self.store.update_lesson_status(lesson_id, "dismissed")
        if updated is None:
            raise KeyError(f"Lesson '{lesson_id}' not found.")
        return updated

    def scaffold_repo_overlay(
        self,
        *,
        repo_full_name: str | None = None,
        open_pr: bool = False,
    ) -> dict[str, Any]:
        """Generate a tailored starter `.agents/skills/vibefab-refinement/SKILL.md` for a target repo."""
        repo = repo_full_name or self.config.target_repo
        repo_path = self._resolve_repo_path(repo)
        ctx = build_repo_refinement_context(repo_path) if repo_path else None
        stack = ctx.target_config.stack if ctx else "generic"
        frozen = ctx.frozen_boundaries if ctx else [".github/workflows/**"]
        cmds = (
            [cmd for _, cmd in ctx.target_config.commands.ordered_verification_steps()]
            if ctx
            else ["pytest -q"]
        )

        content = (
            "---\n"
            "name: vibefab-refinement\n"
            f"description: Repository-specific refinement policy overlay for {repo} ({stack} stack).\n"
            "vibefab_role: refinement\n"
            "---\n\n"
            f"# {repo} — VibeFab Refinement Overlay\n\n"
            "Apply these repository-specific rules on top of VibeFab's core refinement skills:\n\n"
            "## Frozen Boundaries (Untouchable Unless Explicitly Owned)\n"
            + "\n".join(f"- `{p}`" for p in frozen)
            + "\n\n## Mandatory Verification Commands\n"
            + "\n".join(f"- `{c}`" for c in cmds)
            + "\n\n## Standing Domain Invariants\n"
            "- Enforce fail-closed input validation and explicit negative tests on every new boundary.\n"
            "- Read `references/learned-invariants.md` (if present) for promoted post-review lessons.\n"
        )

        pr_url = ""
        if open_pr:
            gh = self._github_provider()
            if hasattr(gh, "create_file_pr"):
                pr = gh.create_file_pr(
                    branch_name="docs/add-vibefab-refinement-overlay",
                    base_branch=self.config.default_branch,
                    file_path=".agents/skills/vibefab-refinement/SKILL.md",
                    content=content,
                    commit_message="docs(refinement): scaffold VibeFab repo refinement overlay skill",
                    pr_title="[Refinement] Add repository vibefab-refinement overlay skill",
                    pr_body="Adds `.agents/skills/vibefab-refinement/SKILL.md` scaffolded by VibeFab Refinement Studio.",
                )
                pr_url = pr.html_url

        return {
            "repo_full_name": repo,
            "path": ".agents/skills/vibefab-refinement/SKILL.md",
            "content": content,
            "pr_url": pr_url,
        }
