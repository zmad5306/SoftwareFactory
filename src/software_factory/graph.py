"""LangGraph stateful cyclic workflow with pre-review QA gate and conditional specialist reviewers."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from software_factory.audit import AuditStore
from software_factory.config import FactoryConfig, TargetRepoConfig
from software_factory.github_client import STATUS_COMMENT_MARKER, GitHubControlPlane
from software_factory.llm import LLMGateway
from software_factory.models import (
    ArchitectOutput,
    CodeReviewOutput,
    DeveloperOutput,
    GitHubIssue,
    InternalUATOutput,
    ParsedIssueMetadata,
    ProductOwnerOutput,
    PullRequestInfo,
    QATestOutput,
    RoleName,
    RunSummary,
    SpecialistReviewBundle,
    StatusLabel,
)
from software_factory.roles.runner import (
    format_verification_failures,
    run_architect,
    run_developer,
    run_internal_uat,
    run_product_owner,
    run_qa_tester,
    run_specialist_reviewer,
)
from software_factory.routing import plan_specialist_reviews
from software_factory.safety import (
    BudgetExceededError,
    CostBudgetTracker,
    EnvironmentToolchainError,
    compute_diff_fingerprint,
    compute_failure_fingerprint,
)
from software_factory.uat.base import ExternalUATProvider, UATProviderRegistry
from software_factory.uat.executor import execute_external_uat
from software_factory.workspace.base import (
    WIP_CHECKPOINT_COMMIT_PREFIX,
    WorkspaceHandle,
    WorkspaceRunner,
)

logger = logging.getLogger(__name__)

_GATE_STAGE_RANK: dict[str, int] = {
    "developer_verification": 1,
    "qa_tester": 2,
    "specialist_reviewers": 3,
    "internal_uat": 4,
}


class FactoryGraphState(TypedDict, total=False):
    """JSON-serializable state persisted across LangGraph SQLite checkpoints."""

    run_id: str
    issue_number: int
    is_rework: bool
    rework_cycles: int
    dev_retry_cycles: int
    stagnant_cycles: int
    furthest_stage_rank: int
    last_diff_fingerprint: str
    last_failure_fingerprint: str
    seen_failure_keys: list[str]
    step_counter: int
    current_stage: str
    rework_feedback: str
    last_rejecting_gate: str
    po_output: dict[str, Any] | None
    architect_output: dict[str, Any] | None
    developer_output: dict[str, Any] | None
    qa_output: dict[str, Any] | None
    review_bundle: dict[str, Any] | None
    uat_output: dict[str, Any] | None
    external_uat_reason: str
    blocked_reason: str
    missing_prerequisites: list[str]
    escalation_reason: str
    final_status: str
    pr_number: int | None
    pr_url: str


@dataclass
class PipelineContext:
    """Non-serialized runtime dependencies injected into LangGraph node closures."""

    config: FactoryConfig
    target_config: TargetRepoConfig
    github: GitHubControlPlane
    workspace: WorkspaceRunner
    handle: WorkspaceHandle
    gateway: LLMGateway
    audit: AuditStore
    budget: CostBudgetTracker
    issue: GitHubIssue
    metadata: ParsedIssueMetadata
    existing_pr: PullRequestInfo | None
    repo_instructions_source: str = ""
    repo_instructions: str = ""
    on_event: Callable[[dict[str, Any]], None] | None = None
    uat_registry: UATProviderRegistry | None = None
    uat_provider: ExternalUATProvider | None = None
    skip_external_uat: bool = False
    uat_provider_name: str | None = None
    uat_model: str | None = None
    uat_effort: str | None = None
    uat_skill: str | None = None


def _emit_event(ctx: PipelineContext, event_type: str, **payload: Any) -> None:
    if ctx.on_event is None:
        return
    try:
        ctx.on_event(
            {
                "type": event_type,
                "timestamp": datetime.now(UTC).isoformat(),
                **payload,
            }
        )
    except Exception:  # noqa: BLE001
        logger.debug("Ignoring pipeline event listener error for %s", event_type, exc_info=True)


def _role_event_forwarder(
    ctx: PipelineContext,
    run_id: str,
) -> Callable[[dict[str, Any]], None] | None:
    if ctx.on_event is None:
        return None
    callback = ctx.on_event

    def _forward(ev: dict[str, Any]) -> None:
        try:
            callback(
                {
                    "run_id": run_id,
                    "issue_number": ctx.issue.number,
                    **ev,
                }
            )
        except Exception:  # noqa: BLE001
            logger.debug("Ignoring forwarded role event error", exc_info=True)

    return _forward


def render_status_comment(
    run_id: str,
    stage: str,
    status: StatusLabel,
    branch_name: str,
    rework_cycles: int,
    max_rework_cycles: int,
    pr_url: str = "",
    detail: str = "",
    usage_summary: str = "",
) -> str:
    """Build the single live-updating status comment posted on the GitHub issue."""
    rework_display = (
        f"{rework_cycles}/{max_rework_cycles}"
        if max_rework_cycles > 0
        else str(rework_cycles)
    )
    lines = [
        STATUS_COMMENT_MARKER,
        "### SoftwareFactory Status",
        f"- **State:** `{status.value}`",
        f"- **Stage:** `{stage}`",
        f"- **Run ID:** `{run_id}`",
        f"- **Branch:** `{branch_name}`",
        f"- **Rework Cycles:** `{rework_display}`",
    ]
    if pr_url:
        lines.append(f"- **Pull Request:** {pr_url}")
    if usage_summary:
        lines.append(f"- **Usage:** {usage_summary}")
    if detail:
        lines.append("")
        lines.append(detail)
    lines.append(f"\n_Updated {datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}_")
    return "\n".join(lines)


def render_pr_description(
    issue: GitHubIssue,
    architect: ArchitectOutput | None,
    developer: DeveloperOutput | None,
    review_bundle: SpecialistReviewBundle | None,
    qa: QATestOutput | None,
    uat: InternalUATOutput | None,
    rework_cycles: int,
    conflicts_auto_resolved: bool,
) -> str:
    """Build the structured PR description for out-of-band UAT."""
    lines = [f"Closes #{issue.number}"]

    protected_hits = review_bundle.routing.protected_paths_hit if review_bundle else []
    if protected_hits:
        joined = ", ".join(f"`{p}`" for p in protected_hits)
        lines.extend(
            [
                "",
                "> [!WARNING]",
                f"> **Protected Path Modified:** This PR modifies sensitive path(s): {joined}. "
                "Security review was automatically enforced; please inspect carefully during out-of-band UAT.",
            ]
        )

    lines.extend(
        [
            "",
            "## Summary",
            developer.summary if (developer and developer.summary) else issue.title,
            "",
            "## Architect Plan",
            architect.plan_summary if (architect and architect.plan_summary) else "_(rework pass)_",
        ]
    )
    if architect and architect.files_to_modify:
        lines.append("")
        lines.append("**Planned files:** " + ", ".join(f"`{f}`" for f in architect.files_to_modify))
    if conflicts_auto_resolved:
        lines.append("")
        lines.append(
            "> **Merge Conflicts:** Synced `main` and resolved merge conflicts autonomously."
        )

    lines.extend(["", "## Pre-Review QA Verification Gate"])
    if qa:
        lines.append(f"- **Decision:** `{qa.decision}`")
        if qa.summary:
            lines.append(f"- **Summary:** {qa.summary}")
        for ev in qa.command_evidence:
            badge = "PASS" if ev.passed else "FAIL"
            lines.append(
                f"- `{ev.name}` (`{ev.command}`): **{badge}** (exit {ev.exit_code}, {ev.duration_seconds}s)"
            )
    else:
        lines.append("- _(no QA evidence recorded)_")

    lines.extend(["", "## Specialist Reviews (Fresh Context)"])
    if review_bundle and review_bundle.reviews:
        for role_key, rev in review_bundle.reviews.items():
            reason = review_bundle.routing.reasons.get(role_key, "")
            reason_suffix = f" _({reason})_" if reason else ""
            lines.append(f"### `{role_key}` — `{rev.decision}`{reason_suffix}")
            if rev.summary:
                lines.append(f"- **Summary:** {rev.summary}")
            for finding in rev.findings:
                loc = f"{finding.file}:{finding.line}" if finding.line else finding.file
                lines.append(f"  - [{finding.severity}] `{loc}`: {finding.message}")
    else:
        lines.append("- _(no specialist reviews recorded)_")

    lines.extend(["", "## Internal UAT Checklist"])
    if uat:
        lines.append(f"- **Decision:** `{uat.decision}` (rework cycles: `{rework_cycles}`)")
        if uat.summary:
            lines.append(f"- **Summary:** {uat.summary}")
        for item in uat.criteria_results:
            box = "x" if item.passed else " "
            ev_text = f" — {item.evidence}" if item.evidence else ""
            lines.append(f"- [{box}] {item.criterion}{ev_text}")
    else:
        lines.append("- _(no UAT checklist recorded)_")

    return "\n".join(line for line in lines if line is not None)


def _usage_summary(ctx: PipelineContext) -> str:
    u = ctx.budget.usage
    return (
        f"{u.total_tokens:,} tokens "
        f"(prompt={u.prompt_tokens:,}, cached={u.cached_tokens:,}, completion={u.completion_tokens:,}) "
        f"~${u.estimated_cost_usd:.4f}"
    )


def _update_issue_status(
    ctx: PipelineContext,
    run_id: str,
    stage: str,
    status: StatusLabel,
    rework_cycles: int,
    pr_url: str = "",
    detail: str = "",
) -> None:
    comment = render_status_comment(
        run_id=run_id,
        stage=stage,
        status=status,
        branch_name=ctx.handle.branch_name,
        rework_cycles=rework_cycles,
        max_rework_cycles=ctx.config.guardrails.max_rework_cycles,
        pr_url=pr_url,
        detail=detail,
        usage_summary=_usage_summary(ctx),
    )
    ctx.github.upsert_status_comment(ctx.issue.number, comment)
    if status == StatusLabel.IN_PROGRESS:
        _emit_event(
            ctx,
            "stage_started",
            run_id=run_id,
            issue_number=ctx.issue.number,
            stage=stage,
            rework_cycles=rework_cycles,
            usage=ctx.budget.usage.model_dump(),
        )


def _record_role_step(
    ctx: PipelineContext,
    *,
    run_id: str,
    role: RoleName,
    model: str,
    iteration: int,
    decision: str,
    usage: Any,
    transcript: list[dict[str, Any]],
    structured_output: dict[str, Any],
    rework_cycles: int = 0,
    summary: str = "",
) -> None:
    ctx.audit.record_role_event(
        run_id=run_id,
        role=role,
        model=model,
        iteration=iteration,
        decision=decision,
        usage=usage,
        transcript=transcript,
        structured_output=structured_output,
    )
    _emit_event(
        ctx,
        "stage_completed",
        run_id=run_id,
        issue_number=ctx.issue.number,
        role=role.value,
        stage=role.value,
        model=model,
        iteration=iteration,
        decision=decision,
        rework_cycles=rework_cycles,
        usage=usage.model_dump(),
        total_usage=ctx.budget.usage.model_dump(),
        summary=summary,
    )


def _build_graph(ctx: PipelineContext) -> StateGraph:
    graph: StateGraph = StateGraph(FactoryGraphState)

    def node_product_owner(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        logger.info("=== Stage %d: Product Owner (issue #%d) ===", step, ctx.issue.number)
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="product_owner",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=state.get("rework_cycles", 0),
        )
        try:
            output, transcript, usage = run_product_owner(
                gateway=ctx.gateway,
                config=ctx.config,
                workspace=ctx.workspace,
                handle=ctx.handle,
                issue=ctx.issue,
                metadata=ctx.metadata,
                budget=ctx.budget,
                on_event=_role_event_forwarder(ctx, state["run_id"]),
            )
            _record_role_step(
                ctx,
                run_id=state["run_id"],
                role=RoleName.PRODUCT_OWNER,
                model=ctx.config.role_config(RoleName.PRODUCT_OWNER).model,
                iteration=step,
                decision=output.decision,
                usage=usage,
                transcript=transcript,
                structured_output=output.model_dump(),
                rework_cycles=state.get("rework_cycles", 0),
                summary=output.summary or output.blocked_reason,
            )
            logger.info(
                "=== Product Owner done: decision=%s (tokens=%d) ===",
                output.decision,
                usage.total_tokens,
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "product_owner",
                "po_output": output.model_dump(),
            }
            if output.decision == "blocked":
                updates["blocked_reason"] = output.blocked_reason or "Blocked by Product Owner"
                updates["missing_prerequisites"] = output.missing_prerequisites
            return updates
        except BudgetExceededError as exc:
            return {
                "step_counter": step,
                "current_stage": "product_owner",
                "escalation_reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "product_owner",
                "escalation_reason": f"Product Owner failed: {exc}",
            }

    def node_architect(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        logger.info("=== Stage %d: Architect (issue #%d) ===", step, ctx.issue.number)
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="architect",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=state.get("rework_cycles", 0),
        )
        po_out = (
            ProductOwnerOutput.model_validate(state["po_output"])
            if state.get("po_output")
            else None
        )
        try:
            output, transcript, usage = run_architect(
                gateway=ctx.gateway,
                config=ctx.config,
                workspace=ctx.workspace,
                handle=ctx.handle,
                target_config=ctx.target_config,
                issue=ctx.issue,
                metadata=ctx.metadata,
                po_output=po_out,
                existing_pr=ctx.existing_pr,
                conflict_info=ctx.handle.conflict_info,
                is_rework=state.get("is_rework", False),
                budget=ctx.budget,
                repo_instructions_source=ctx.repo_instructions_source,
                repo_instructions=ctx.repo_instructions,
                on_event=_role_event_forwarder(ctx, state["run_id"]),
            )
            _record_role_step(
                ctx,
                run_id=state["run_id"],
                role=RoleName.ARCHITECT,
                model=ctx.config.role_config(RoleName.ARCHITECT).model,
                iteration=step,
                decision=output.decision,
                usage=usage,
                transcript=transcript,
                structured_output=output.model_dump(),
                rework_cycles=state.get("rework_cycles", 0),
                summary=output.plan_summary or output.blocked_reason,
            )
            logger.info(
                "=== Architect done: decision=%s files=%d (tokens=%d) ===",
                output.decision,
                len(output.files_to_modify),
                usage.total_tokens,
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "architect",
                "architect_output": output.model_dump(),
            }
            if output.decision == "blocked":
                updates["blocked_reason"] = output.blocked_reason or "Blocked by Architect"
                updates["missing_prerequisites"] = output.missing_prerequisites
            return updates
        except BudgetExceededError as exc:
            return {
                "step_counter": step,
                "current_stage": "architect",
                "escalation_reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "architect",
                "escalation_reason": f"Architect failed: {exc}",
            }

    def node_developer(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        rework_cycles = state.get("rework_cycles", 0)
        dev_retry_cycles = state.get("dev_retry_cycles", 0)
        logger.info(
            "=== Stage %d: Developer (issue #%d, rework=%d, dev_retry=%d) ===",
            step,
            ctx.issue.number,
            rework_cycles,
            dev_retry_cycles,
        )
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="developer",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=rework_cycles,
        )
        po_out = (
            ProductOwnerOutput.model_validate(state["po_output"])
            if state.get("po_output")
            else None
        )
        arch_out = ArchitectOutput.model_validate(state["architect_output"])
        prev_dev_out = (
            DeveloperOutput.model_validate(state["developer_output"])
            if state.get("developer_output")
            else None
        )
        try:
            output, transcript, usage = run_developer(
                gateway=ctx.gateway,
                config=ctx.config,
                workspace=ctx.workspace,
                handle=ctx.handle,
                target_config=ctx.target_config,
                issue=ctx.issue,
                po_output=po_out,
                architect_output=arch_out,
                conflict_info=ctx.handle.conflict_info,
                rework_feedback=state.get("rework_feedback", ""),
                rework_cycle=rework_cycles,
                dev_retry_cycle=dev_retry_cycles,
                previous_developer_output=prev_dev_out,
                budget=ctx.budget,
                repo_instructions_source=ctx.repo_instructions_source,
                repo_instructions=ctx.repo_instructions,
                on_event=_role_event_forwarder(ctx, state["run_id"]),
            )
            # Re-detect target stack if repo started empty/generic and Developer scaffolded build files.
            if ctx.target_config.stack == "generic" and ctx.config.target_repo_config_override is None:
                refreshed = TargetRepoConfig.load_or_detect(ctx.handle.worktree_path)
                if refreshed.stack != "generic":
                    logger.info(
                        "Detected stack after implementation: %s (%s)",
                        refreshed.stack,
                        refreshed.source,
                    )
                    ctx.target_config = refreshed
            dev_decision = "completed" if output.local_checks_passed else "fail"
            _record_role_step(
                ctx,
                run_id=state["run_id"],
                role=RoleName.DEVELOPER,
                model=ctx.config.role_config(RoleName.DEVELOPER).model,
                iteration=step,
                decision=dev_decision,
                usage=usage,
                transcript=transcript,
                structured_output=output.model_dump(),
                rework_cycles=rework_cycles,
                summary=(
                    output.summary
                    if output.local_checks_passed
                    else (
                        "Developer local verification checks failed; retrying in fresh context."
                    )
                ),
            )
            logger.info(
                "=== Developer done: files_changed=%d local_checks_passed=%s (tokens=%d) ===",
                len(output.files_changed),
                output.local_checks_passed,
                usage.total_tokens,
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "developer",
                "developer_output": output.model_dump(),
            }
            if not output.local_checks_passed:
                updates["last_rejecting_gate"] = "developer_verification"
                updates["rework_feedback"] = format_verification_failures(
                    header="Developer Local Verification Failed",
                    summary=(
                        "Developer exhausted its turn without passing local verification checks; "
                        "retrying in a fresh context before QA."
                    ),
                    failures=output.failures,
                    evidence=output.command_evidence,
                )
            return updates
        except (BudgetExceededError, EnvironmentToolchainError) as exc:
            return {
                "step_counter": step,
                "current_stage": "developer",
                "escalation_reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "developer",
                "escalation_reason": f"Developer failed: {exc}",
            }

    def node_qa_tester(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        # Re-detect target stack if repo started empty/generic and Developer scaffolded build files.
        if ctx.target_config.stack == "generic" and ctx.config.target_repo_config_override is None:
            refreshed = TargetRepoConfig.load_or_detect(ctx.handle.worktree_path)
            if refreshed.stack != "generic":
                logger.info(
                    "Detected stack after implementation: %s (%s)",
                    refreshed.stack,
                    refreshed.source,
                )
                ctx.target_config = refreshed
        logger.info(
            "=== Stage %d: QA Tester (issue #%d, stack=%s) ===",
            step,
            ctx.issue.number,
            ctx.target_config.stack,
        )
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="qa_gate",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=state.get("rework_cycles", 0),
        )
        po_out = (
            ProductOwnerOutput.model_validate(state["po_output"])
            if state.get("po_output")
            else None
        )
        try:
            output, transcript, usage = run_qa_tester(
                gateway=ctx.gateway,
                config=ctx.config,
                workspace=ctx.workspace,
                handle=ctx.handle,
                target_config=ctx.target_config,
                issue=ctx.issue,
                po_output=po_out,
                budget=ctx.budget,
                on_event=_role_event_forwarder(ctx, state["run_id"]),
            )
            _record_role_step(
                ctx,
                run_id=state["run_id"],
                role=RoleName.QA_TESTER,
                model=(
                    ctx.config.role_config(RoleName.QA_TESTER).model
                    if transcript
                    else "deterministic-gate"
                ),
                iteration=step,
                decision=output.decision,
                usage=usage,
                transcript=transcript,
                structured_output=output.model_dump(),
                rework_cycles=state.get("rework_cycles", 0),
                summary=output.summary,
            )
            logger.info(
                "=== QA Tester done: decision=%s commands=%d (tokens=%d) ===",
                output.decision,
                len(output.command_evidence),
                usage.total_tokens,
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "qa_tester",
                "qa_output": output.model_dump(),
            }
            if output.decision == "fail":
                updates["last_rejecting_gate"] = "qa_tester"
                updates["rework_feedback"] = format_verification_failures(
                    header="QA Verification Gate Failed",
                    summary=output.summary,
                    failures=output.failures,
                    evidence=output.command_evidence,
                )
            return updates
        except (BudgetExceededError, EnvironmentToolchainError) as exc:
            return {
                "step_counter": step,
                "current_stage": "qa_tester",
                "escalation_reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "qa_tester",
                "escalation_reason": f"QA Tester failed: {exc}",
            }

    def node_specialist_reviewers(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0)
        rework_cycles = state.get("rework_cycles", 0)
        po_out = (
            ProductOwnerOutput.model_validate(state["po_output"])
            if state.get("po_output")
            else None
        )
        arch_out = ArchitectOutput.model_validate(state["architect_output"])

        changed_files = ctx.workspace.get_changed_files(ctx.handle)
        routing = plan_specialist_reviews(
            changed_files=changed_files,
            protected_paths=ctx.target_config.protected_paths,
            architect_risk_surfaces=list(arch_out.risk_surfaces),
        )
        _emit_event(
            ctx,
            "review_routing",
            run_id=state["run_id"],
            issue_number=ctx.issue.number,
            reviewers=[r.value for r in routing.reviewers],
            touched_files=routing.touched_files,
            protected_paths_hit=routing.protected_paths_hit,
            reasons=routing.reasons,
        )

        reviews: dict[str, CodeReviewOutput] = {}
        rejection_blocks: list[str] = []

        try:
            for reviewer_role in routing.reviewers:
                step += 1
                logger.info(
                    "=== Stage %d: Specialist Reviewer %s (issue #%d) ===",
                    step,
                    reviewer_role.value,
                    ctx.issue.number,
                )
                _update_issue_status(
                    ctx,
                    run_id=state["run_id"],
                    stage=reviewer_role.value,
                    status=StatusLabel.IN_PROGRESS,
                    rework_cycles=rework_cycles,
                )
                output, transcript, usage = run_specialist_reviewer(
                    role=reviewer_role,
                    gateway=ctx.gateway,
                    config=ctx.config,
                    workspace=ctx.workspace,
                    handle=ctx.handle,
                    issue=ctx.issue,
                    po_output=po_out,
                    architect_output=arch_out,
                    budget=ctx.budget,
                    protected_paths_hit=routing.protected_paths_hit,
                    trigger_reason=routing.reasons.get(reviewer_role.value, ""),
                    on_event=_role_event_forwarder(ctx, state["run_id"]),
                )
                _record_role_step(
                    ctx,
                    run_id=state["run_id"],
                    role=reviewer_role,
                    model=ctx.config.role_config(reviewer_role).model,
                    iteration=step,
                    decision=output.decision,
                    usage=usage,
                    transcript=transcript,
                    structured_output=output.model_dump(),
                    rework_cycles=rework_cycles,
                    summary=output.summary,
                )
                reviews[reviewer_role.value] = output
                logger.info(
                    "=== %s done: decision=%s findings=%d (tokens=%d) ===",
                    reviewer_role.value,
                    output.decision,
                    len(output.findings),
                    usage.total_tokens,
                )
                if output.decision == "reject":
                    finding_lines = [
                        f"- [{f.severity}] {f.file}:{f.line or ''} {f.message} ({f.suggestion})"
                        for f in output.findings
                    ]
                    rejection_blocks.append(
                        f"[{reviewer_role.value} Rejected]\n{output.summary}\n"
                        + "\n".join(finding_lines)
                    )

            overall_decision: Literal["approve", "reject"] = (
                "reject" if rejection_blocks else "approve"
            )
            bundle = SpecialistReviewBundle(
                decision=overall_decision,
                routing=routing,
                reviews=reviews,
                summary=(
                    "All specialist reviewers approved."
                    if overall_decision == "approve"
                    else f"{len(rejection_blocks)} specialist reviewer(s) requested changes."
                ),
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "specialist_reviewers",
                "review_bundle": bundle.model_dump(),
            }
            if overall_decision == "reject":
                updates["last_rejecting_gate"] = "specialist_reviewers"
                updates["rework_feedback"] = "\n\n".join(rejection_blocks)
            return updates
        except BudgetExceededError as exc:
            return {
                "step_counter": step,
                "current_stage": "specialist_reviewers",
                "escalation_reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "specialist_reviewers",
                "escalation_reason": f"Specialist Reviewers failed: {exc}",
            }

    def node_internal_uat(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        logger.info("=== Stage %d: Internal UAT (issue #%d) ===", step, ctx.issue.number)
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="internal_uat",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=state.get("rework_cycles", 0),
        )
        po_out = (
            ProductOwnerOutput.model_validate(state["po_output"])
            if state.get("po_output")
            else None
        )
        review_bundle = SpecialistReviewBundle.model_validate(state["review_bundle"])
        qa_out = QATestOutput.model_validate(state["qa_output"])
        try:
            output, transcript, usage = run_internal_uat(
                gateway=ctx.gateway,
                config=ctx.config,
                workspace=ctx.workspace,
                handle=ctx.handle,
                issue=ctx.issue,
                po_output=po_out,
                review_bundle=review_bundle,
                qa_output=qa_out,
                existing_pr=ctx.existing_pr,
                budget=ctx.budget,
                on_event=_role_event_forwarder(ctx, state["run_id"]),
            )
            _record_role_step(
                ctx,
                run_id=state["run_id"],
                role=RoleName.INTERNAL_UAT,
                model=ctx.config.role_config(RoleName.INTERNAL_UAT).model,
                iteration=step,
                decision=output.decision,
                usage=usage,
                transcript=transcript,
                structured_output=output.model_dump(),
                rework_cycles=state.get("rework_cycles", 0),
                summary=output.summary,
            )
            logger.info(
                "=== Internal UAT done: decision=%s criteria=%d (tokens=%d) ===",
                output.decision,
                len(output.criteria_results),
                usage.total_tokens,
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "internal_uat",
                "uat_output": output.model_dump(),
            }
            if output.decision == "reject":
                failed_criteria = [
                    f"- UNMET: {c.criterion} ({c.evidence})"
                    for c in output.criteria_results
                    if not c.passed
                ]
                updates["last_rejecting_gate"] = "internal_uat"
                updates["rework_feedback"] = (
                    f"[Internal UAT Rejected]\n{output.summary}\n{output.feedback}\n"
                    + "\n".join(failed_criteria)
                )
            return updates
        except BudgetExceededError as exc:
            return {
                "step_counter": step,
                "current_stage": "internal_uat",
                "escalation_reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "internal_uat",
                "escalation_reason": f"Internal UAT failed: {exc}",
            }

    def node_rework_router(state: FactoryGraphState) -> FactoryGraphState:
        gate = state.get("last_rejecting_gate", "unknown")
        is_dev_retry = gate == "developer_verification"
        next_cycles = state.get("rework_cycles", 0) + (0 if is_dev_retry else 1)
        next_dev_retries = state.get("dev_retry_cycles", 0) + (1 if is_dev_retry else 0)
        feedback = state.get("rework_feedback", "")
        max_cycles = ctx.config.guardrails.max_rework_cycles
        max_stagnant = ctx.config.guardrails.max_stagnant_cycles

        prev_stagnant = state.get("stagnant_cycles", 0)
        prev_furthest_rank = state.get("furthest_stage_rank", 0)
        prev_diff_fp = state.get("last_diff_fingerprint", "")
        prev_fail_fp = state.get("last_failure_fingerprint", "")
        seen_keys = list(state.get("seen_failure_keys") or [])

        gate_rank = _GATE_STAGE_RANK.get(gate, 0)
        diff_fp = compute_diff_fingerprint(ctx.workspace.get_diff(ctx.handle, against_base=True))
        fail_fp = compute_failure_fingerprint(
            gate,
            [],
            feedback,
            worktree_root=ctx.handle.worktree_path,
        )
        state_key = f"{gate}:{fail_fp}"

        advanced_stage = gate_rank > prev_furthest_rank
        diff_changed = (not prev_diff_fp) or (diff_fp != prev_diff_fp)
        new_failure = (not prev_fail_fp) or (
            fail_fp != prev_fail_fp and state_key not in seen_keys
        )
        made_progress = advanced_stage or (diff_changed and new_failure)
        next_stagnant = 0 if made_progress else (prev_stagnant + 1)

        updates: FactoryGraphState = {
            "rework_cycles": next_cycles,
            "dev_retry_cycles": next_dev_retries,
            "stagnant_cycles": next_stagnant,
            "furthest_stage_rank": max(prev_furthest_rank, gate_rank),
            "last_diff_fingerprint": diff_fp,
            "last_failure_fingerprint": fail_fp,
            "seen_failure_keys": (seen_keys + [state_key])[-20:],
            "current_stage": "rework_router",
        }
        _emit_event(
            ctx,
            "rework_triggered",
            run_id=state["run_id"],
            issue_number=ctx.issue.number,
            rework_cycles=next_cycles,
            dev_retry_cycles=next_dev_retries,
            is_dev_retry=is_dev_retry,
            max_rework_cycles=max_cycles,
            stagnant_cycles=next_stagnant,
            max_stagnant_cycles=max_stagnant,
            made_progress=made_progress,
            rejecting_gate=gate,
            feedback=feedback[:400],
        )

        try:
            ctx.budget.check()
        except BudgetExceededError as exc:
            updates["escalation_reason"] = str(exc)
            return updates

        if max_stagnant > 0 and next_stagnant >= max_stagnant:
            updates["escalation_reason"] = (
                f"Pipeline stalled: {next_stagnant} consecutive cycle(s) without forward "
                f"progress at `{gate}` (rework cycles: {next_cycles}, dev retries: {next_dev_retries}).\n\n"
                f"Last feedback:\n{feedback}"
            )
        elif not is_dev_retry and max_cycles > 0 and next_cycles > max_cycles:
            updates["escalation_reason"] = (
                f"Exceeded maximum rework cycles ({max_cycles}) after rejection from "
                f"`{gate}`.\n\n"
                f"Last feedback:\n{feedback}"
            )
        return updates

    def node_publish_pr(state: FactoryGraphState) -> FactoryGraphState:
        rework_cycles = state.get("rework_cycles", 0)
        unresolved = ctx.workspace.find_unresolved_conflicts(ctx.handle)
        if unresolved:
            return {
                "current_stage": "publish_pr",
                "escalation_reason": (
                    f"Refusing to publish PR: unresolved merge conflict markers remain in "
                    f"{', '.join(unresolved)}"
                ),
            }

        try:
            commit_msg = (
                f"fix: address review feedback for #{ctx.issue.number}"
                if state.get("is_rework")
                else f"feat: implement #{ctx.issue.number} - {ctx.issue.title}"
            )
            ctx.workspace.commit_all(ctx.handle, commit_msg)
            final_diff = ctx.workspace.get_diff(ctx.handle, against_base=True)
            ctx.audit.save_diff_artifact(state["run_id"], final_diff)
            ctx.workspace.push_branch(ctx.handle)

            arch_out = (
                ArchitectOutput.model_validate(state["architect_output"])
                if state.get("architect_output")
                else None
            )
            dev_out = (
                DeveloperOutput.model_validate(state["developer_output"])
                if state.get("developer_output")
                else None
            )
            rev_bundle = (
                SpecialistReviewBundle.model_validate(state["review_bundle"])
                if state.get("review_bundle")
                else None
            )
            qa_out = (
                QATestOutput.model_validate(state["qa_output"]) if state.get("qa_output") else None
            )
            uat_out = (
                InternalUATOutput.model_validate(state["uat_output"])
                if state.get("uat_output")
                else None
            )

            conflicts_resolved = bool(
                ctx.handle.conflict_info and ctx.handle.conflict_info.has_conflicts
            )
            pr_body = render_pr_description(
                issue=ctx.issue,
                architect=arch_out,
                developer=dev_out,
                review_bundle=rev_bundle,
                qa=qa_out,
                uat=uat_out,
                rework_cycles=rework_cycles,
                conflicts_auto_resolved=conflicts_resolved,
            )
            pr_title = f"[Factory #{ctx.issue.number}] {ctx.issue.title}"
            pr = ctx.github.open_or_update_pr(
                head_branch=ctx.handle.branch_name,
                base_branch=ctx.handle.base_branch,
                title=pr_title,
                body=pr_body,
            )
            ctx.github.set_status_label(ctx.issue.number, StatusLabel.READY_FOR_UAT)
            _update_issue_status(
                ctx,
                run_id=state["run_id"],
                stage="ready_for_uat",
                status=StatusLabel.READY_FOR_UAT,
                rework_cycles=rework_cycles,
                pr_url=pr.html_url,
                detail="Pre-review QA gate, specialist reviews, and Internal UAT all passed. Ready for out-of-band UAT.",
            )
            return {
                "current_stage": "publish_pr",
                "final_status": StatusLabel.READY_FOR_UAT.value,
                "pr_number": pr.number,
                "pr_url": pr.html_url,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "current_stage": "publish_pr",
                "escalation_reason": f"Failed to publish PR: {exc}",
            }

    def node_mark_blocked(state: FactoryGraphState) -> FactoryGraphState:
        reason = state.get("blocked_reason", "Missing prerequisite detected.")
        missing = state.get("missing_prerequisites") or []
        detail_lines = [f"**Blocked Reason:** {reason}"]
        if missing:
            detail_lines.append("**Missing Prerequisites:**")
            detail_lines.extend(f"- {item}" for item in missing)
        ctx.github.set_status_label(ctx.issue.number, StatusLabel.BLOCKED)
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage=state.get("current_stage", "blocked"),
            status=StatusLabel.BLOCKED,
            rework_cycles=state.get("rework_cycles", 0),
            detail="\n".join(detail_lines),
        )
        return {
            "final_status": StatusLabel.BLOCKED.value,
            "current_stage": "blocked",
        }

    def node_mark_needs_human(state: FactoryGraphState) -> FactoryGraphState:
        reason = state.get("escalation_reason", "Escalated to human triage.")
        wip_notes: list[str] = []

        # Always persist any worktree diff to the audit artifact store so Run History
        # displays partial progress even when escalating before PR publication.
        wip_diff = ""
        try:
            wip_diff = ctx.workspace.get_diff(ctx.handle, against_base=True)
            if wip_diff.strip():
                ctx.audit.save_diff_artifact(state["run_id"], wip_diff)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not capture WIP diff on escalation: %s", exc)

        if ctx.config.guardrails.preserve_wip_on_escalation:
            try:
                unresolved = ctx.workspace.find_unresolved_conflicts(ctx.handle)
                if unresolved:
                    wip_notes.append(
                        f"WIP diff saved to audit history; skipped WIP commit due to unresolved "
                        f"conflict markers in {', '.join(unresolved)}."
                    )
                else:
                    committed = ctx.workspace.commit_all(
                        ctx.handle,
                        f"{WIP_CHECKPOINT_COMMIT_PREFIX} (#{ctx.issue.number})",
                    )
                    if committed or wip_diff.strip():
                        ctx.handle.preserve_branch = True
                        wip_notes.append(
                            f"WIP changes checkpointed on local branch `{ctx.handle.branch_name}` "
                            "(preserved across worktree cleanup) and saved to the run diff artifact."
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to checkpoint WIP commit on escalation: %s", exc)

        detail = f"**Escalation Diagnostic:**\n{reason}"
        if wip_notes:
            detail += "\n\n" + "\n".join(f"- {note}" for note in wip_notes)

        ctx.github.set_status_label(ctx.issue.number, StatusLabel.NEEDS_HUMAN)
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage=state.get("current_stage", "needs_human"),
            status=StatusLabel.NEEDS_HUMAN,
            rework_cycles=state.get("rework_cycles", 0),
            detail=detail,
        )
        return {
            "final_status": StatusLabel.NEEDS_HUMAN.value,
            "current_stage": "needs_human",
        }

    def _inline_external_uat_enabled() -> bool:
        if ctx.skip_external_uat or not ctx.config.external_uat.run_inline:
            return False
        if ctx.target_config.uat.enabled is not None:
            return ctx.target_config.uat.enabled
        return ctx.config.external_uat.enabled

    def node_external_uat(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        rework_cycles = state.get("rework_cycles", 0)
        pr_number = state.get("pr_number")
        pr_url = state.get("pr_url") or ""

        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="external_uat",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=rework_cycles,
            pr_url=pr_url,
            detail="Running automated external UAT acceptance review...",
        )

        # Refresh issue & PR so prior UAT rejection counts and PR body/comments are up to date.
        fresh_issue = ctx.github.get_issue(ctx.issue.number)
        pr = ctx.github.find_open_pr_for_issue(ctx.issue.number)
        if pr is None and pr_number is not None:
            pr = PullRequestInfo(
                number=int(pr_number),
                title=f"[Factory #{ctx.issue.number}] {ctx.issue.title}",
                head_branch=ctx.handle.branch_name,
                base_branch=ctx.handle.base_branch,
                html_url=pr_url,
                state="open",
            )
        if pr is None:
            reason = "External UAT skipped: could not locate open Pull Request."
            ctx.github.set_status_label(ctx.issue.number, StatusLabel.READY_FOR_UAT)
            return {
                "step_counter": step,
                "current_stage": "external_uat",
                "final_status": StatusLabel.READY_FOR_UAT.value,
                "external_uat_reason": reason,
            }

        outcome = execute_external_uat(
            config=ctx.config,
            target_config=ctx.target_config,
            github=ctx.github,
            workspace=ctx.workspace,
            handle=ctx.handle,
            audit=ctx.audit,
            issue=fresh_issue,
            metadata=ctx.metadata,
            pr=pr,
            run_id=state["run_id"],
            iteration=step,
            registry=ctx.uat_registry,
            provider_override=ctx.uat_provider,
            cli_provider=ctx.uat_provider_name,
            cli_model=ctx.uat_model,
            cli_effort=ctx.uat_effort,
            cli_skill=ctx.uat_skill,
            on_event=_role_event_forwarder(ctx, state["run_id"]),
        )

        if outcome.result is not None:
            ctx.budget.usage = ctx.budget.usage.add(outcome.result.usage)

        if not outcome.skipped:
            model_label = (
                f"{outcome.result.provider}/{outcome.result.model} ({outcome.result.effort})"
                if outcome.result is not None
                else (
                    f"{outcome.settings.provider}/{outcome.settings.model} ({outcome.settings.effort})"
                    if outcome.settings is not None
                    else "external_uat"
                )
            )
            _emit_event(
                ctx,
                "stage_completed",
                run_id=state["run_id"],
                issue_number=ctx.issue.number,
                role=RoleName.EXTERNAL_UAT.value,
                stage=RoleName.EXTERNAL_UAT.value,
                model=model_label,
                iteration=step,
                decision=outcome.decision,
                rework_cycles=rework_cycles,
                usage=(outcome.result.usage.model_dump() if outcome.result else {}),
                total_usage=ctx.budget.usage.model_dump(),
                summary=outcome.reason,
            )

        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="external_uat",
            status=outcome.final_status,
            rework_cycles=rework_cycles,
            pr_url=pr_url,
            detail=outcome.reason,
        )
        return {
            "step_counter": step,
            "current_stage": "external_uat",
            "final_status": outcome.final_status.value,
            "external_uat_reason": outcome.reason,
        }

    # Register nodes
    graph.add_node("product_owner", node_product_owner)
    graph.add_node("architect", node_architect)
    graph.add_node("developer", node_developer)
    graph.add_node("qa_tester", node_qa_tester)
    graph.add_node("specialist_reviewers", node_specialist_reviewers)
    graph.add_node("internal_uat", node_internal_uat)
    graph.add_node("rework_router", node_rework_router)
    graph.add_node("publish_pr", node_publish_pr)
    graph.add_node("external_uat", node_external_uat)
    graph.add_node("mark_blocked", node_mark_blocked)
    graph.add_node("mark_needs_human", node_mark_needs_human)

    # Conditional edges
    def route_entry(state: FactoryGraphState) -> str:
        return "architect" if state.get("is_rework") else "product_owner"

    def route_after_po(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        if (state.get("po_output") or {}).get("decision") == "blocked":
            return "mark_blocked"
        return "architect"

    def route_after_architect(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        if (state.get("architect_output") or {}).get("decision") == "blocked":
            return "mark_blocked"
        return "developer"

    def route_after_developer(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        dev_out = state.get("developer_output") or {}
        if not dev_out.get("local_checks_passed", False):
            return "rework_router"
        return "qa_tester"

    def route_after_qa(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        if (state.get("qa_output") or {}).get("decision") == "pass":
            return "specialist_reviewers"
        return "rework_router"

    def route_after_reviewers(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        if (state.get("review_bundle") or {}).get("decision") == "approve":
            return "internal_uat"
        return "rework_router"

    def route_after_uat(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        if (state.get("uat_output") or {}).get("decision") == "accept":
            return "publish_pr"
        return "rework_router"

    def route_after_rework(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        return "developer"

    def route_after_publish(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        if _inline_external_uat_enabled():
            return "external_uat"
        return END

    graph.add_conditional_edges(START, route_entry, ["product_owner", "architect"])
    graph.add_conditional_edges(
        "product_owner", route_after_po, ["architect", "mark_blocked", "mark_needs_human"]
    )
    graph.add_conditional_edges(
        "architect", route_after_architect, ["developer", "mark_blocked", "mark_needs_human"]
    )
    graph.add_conditional_edges(
        "developer", route_after_developer, ["qa_tester", "rework_router", "mark_needs_human"]
    )
    graph.add_conditional_edges(
        "qa_tester",
        route_after_qa,
        ["specialist_reviewers", "rework_router", "mark_needs_human"],
    )
    graph.add_conditional_edges(
        "specialist_reviewers",
        route_after_reviewers,
        ["internal_uat", "rework_router", "mark_needs_human"],
    )
    graph.add_conditional_edges(
        "internal_uat", route_after_uat, ["publish_pr", "rework_router", "mark_needs_human"]
    )
    graph.add_conditional_edges(
        "rework_router", route_after_rework, ["developer", "mark_needs_human"]
    )
    graph.add_conditional_edges(
        "publish_pr", route_after_publish, ["external_uat", "mark_needs_human", END]
    )
    graph.add_edge("external_uat", END)
    graph.add_edge("mark_blocked", END)
    graph.add_edge("mark_needs_human", END)

    return graph


def execute_issue_pipeline(ctx: PipelineContext, run_id: str) -> RunSummary:
    """Compile and execute the LangGraph workflow with durable SQLite checkpoints."""
    started_at = datetime.now(UTC).isoformat()
    ctx.config.checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)
    ctx.audit.start_run(
        run_id=run_id,
        issue_number=ctx.issue.number,
        issue_title=ctx.issue.title,
        is_rework=ctx.handle.is_rework,
        branch_name=ctx.handle.branch_name,
        target_repo=ctx.config.target_repo,
    )
    ctx.github.set_status_label(ctx.issue.number, StatusLabel.IN_PROGRESS)
    _emit_event(
        ctx,
        "run_started",
        run_id=run_id,
        target_repo=ctx.config.target_repo,
        issue_number=ctx.issue.number,
        issue_title=ctx.issue.title,
        is_rework=ctx.handle.is_rework,
        branch_name=ctx.handle.branch_name,
        max_rework_cycles=ctx.config.guardrails.max_rework_cycles,
        max_stagnant_cycles=ctx.config.guardrails.max_stagnant_cycles,
        max_wall_time_seconds=ctx.config.guardrails.max_wall_time_seconds,
        max_tokens=ctx.config.guardrails.max_tokens_per_issue,
        max_cost_usd=ctx.config.guardrails.max_cost_usd_per_issue,
    )

    initial_state: FactoryGraphState = {
        "run_id": run_id,
        "issue_number": ctx.issue.number,
        "is_rework": ctx.handle.is_rework,
        "rework_cycles": 0,
        "dev_retry_cycles": 0,
        "stagnant_cycles": 0,
        "furthest_stage_rank": 0,
        "last_diff_fingerprint": "",
        "last_failure_fingerprint": "",
        "seen_failure_keys": [],
        "step_counter": 0,
        "current_stage": "init",
        "rework_feedback": "",
        "last_rejecting_gate": "",
        "external_uat_reason": "",
        "blocked_reason": "",
        "missing_prerequisites": [],
        "escalation_reason": "",
    }

    builder = _build_graph(ctx)
    with SqliteSaver.from_conn_string(str(ctx.config.checkpoint_db_path)) as checkpointer:
        compiled = builder.compile(checkpointer=checkpointer)
        final_state = compiled.invoke(
            initial_state,
            config={"configurable": {"thread_id": run_id}, "recursion_limit": 200},
        )

    final_status = StatusLabel(final_state.get("final_status") or StatusLabel.NEEDS_HUMAN.value)
    reason = (
        final_state.get("blocked_reason")
        or final_state.get("escalation_reason")
        or final_state.get("external_uat_reason")
        or ("Ready for out-of-band UAT" if final_status == StatusLabel.READY_FOR_UAT else "")
    )
    summary = RunSummary(
        run_id=run_id,
        target_repo=ctx.config.target_repo,
        issue_number=ctx.issue.number,
        issue_title=ctx.issue.title,
        is_rework=ctx.handle.is_rework,
        final_status=final_status,
        branch_name=ctx.handle.branch_name,
        pr_number=final_state.get("pr_number"),
        pr_url=final_state.get("pr_url") or "",
        rework_cycles=int(final_state.get("rework_cycles", 0)),
        usage=ctx.budget.usage,
        reason=reason,
        started_at=started_at,
        finished_at=datetime.now(UTC).isoformat(),
    )
    ctx.audit.finish_run(summary)
    _emit_event(ctx, "run_finished", run_id=run_id, summary=summary.model_dump())
    return summary
