"""External UAT execution coordinator and deterministic GitHub contract enforcer."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig, TargetRepoConfig
from vibefab.github_client import GitHubControlPlane
from vibefab.integrity import format_integrity_violations, run_diff_integrity_guards
from vibefab.models import (
    CommandEvidence,
    GitHubIssue,
    ParsedIssueMetadata,
    PullRequestInfo,
    RoleName,
    StatusLabel,
    TokenUsage,
)
from vibefab.uat.antigravity import AntigravityCLIProvider
from vibefab.uat.base import ExternalUATProvider, UATProviderRegistry
from vibefab.uat.claude import ClaudeCLIProvider
from vibefab.uat.codex import CodexCLIProvider
from vibefab.uat.custom_command import CustomCommandUATProvider, MockExternalUATProvider
from vibefab.uat.models import (
    UAT_APPROVAL_MARKER,
    UAT_COMMENT_MARKER,
    UAT_REJECTION_MARKER,
    UAT_REJECTION_MARKERS,
    ExternalUATRequest,
    ExternalUATRunResult,
    ResolvedUATSettings,
    UATFinding,
)
from vibefab.uat.skill import build_uat_prompt, resolve_uat_settings
from vibefab.workspace.base import WorkspaceHandle, WorkspaceRunner

logger = logging.getLogger(__name__)


def build_default_uat_registry() -> UATProviderRegistry:
    """Create the default `UATProviderRegistry` with built-in providers registered."""
    registry = UATProviderRegistry()
    registry.register("antigravity", AntigravityCLIProvider, aliases=("agy", "antigravity-cli"))
    registry.register("claude", ClaudeCLIProvider, aliases=("claude-code", "claude-cli"))
    registry.register("codex", CodexCLIProvider, aliases=("codex-cli", "openai-codex"))
    registry.register("command", CustomCommandUATProvider, aliases=("cli", "custom", "shell"))
    registry.register("mock", MockExternalUATProvider)
    return registry


default_uat_registry = build_default_uat_registry()


def count_prior_uat_rejections(issue: GitHubIssue, pr: PullRequestInfo | None) -> int:
    """Count prior automated external UAT `request_changes` rounds on this issue/PR."""
    count = 0
    seen_ids: set[int] = set()
    for comment in issue.comments:
        if comment.id in seen_ids:
            continue
        seen_ids.add(comment.id)
        if any(marker in comment.body for marker in UAT_REJECTION_MARKERS):
            count += 1
    if pr is not None:
        for comment in pr.comments:
            if comment.id in seen_ids:
                continue
            seen_ids.add(comment.id)
            if any(marker in comment.body for marker in UAT_REJECTION_MARKERS):
                count += 1
    return count


def render_uat_pr_comment(
    result: ExternalUATRunResult,
    *,
    merged: bool,
    auto_merge_enabled: bool,
    escalated_reason: str = "",
) -> str:
    """Render a clean, structured GitHub PR comment recording the external UAT verdict."""
    verdict = result.verdict
    marker = UAT_APPROVAL_MARKER if verdict.decision == "approve" else UAT_REJECTION_MARKER
    badge = "APPROVED" if verdict.decision == "approve" else "CHANGES REQUESTED"
    skill_desc = (
        f"`{result.skill_name}` ({result.skill_path})"
        if result.skill_name and result.skill_path
        else (f"`{result.skill_name}`" if result.skill_name else "_(default contract)_")
    )

    lines = [
        UAT_COMMENT_MARKER,
        marker,
        f"### External UAT Verdict — **{badge}**",
        f"- **Provider / Model:** `{result.provider}` / `{result.model}` (effort: `{result.effort}`)",
        f"- **Skill:** {skill_desc}",
        f"- **Duration:** {result.duration_seconds:.1f}s",
    ]
    if verdict.confidence:
        lines.append(f"- **Confidence:** `{verdict.confidence}`")
    if verdict.decision == "approve":
        if merged:
            lines.append("- **Action:** PR merged automatically by VibeFab.")
        elif not auto_merge_enabled:
            lines.append("- **Action:** Approved (`auto_merge: false`; ready for manual merge).")
    elif escalated_reason:
        lines.append(f"- **Action:** Escalated to `status:needs-human` ({escalated_reason}).")
    else:
        lines.append(
            "- **Action:** Transitioned issue to `status:changes-requested` for autonomous rework."
        )

    if verdict.summary:
        lines.extend(["", "#### Summary", verdict.summary])

    if verdict.criteria_results:
        lines.extend(["", "#### Acceptance Criteria"])
        for item in verdict.criteria_results:
            box = "x" if item.passed else " "
            ev = f" — {item.evidence}" if item.evidence else ""
            lines.append(f"- [{box}] {item.criterion}{ev}")

    if verdict.findings:
        lines.extend(["", "#### Findings"])
        for f in verdict.findings:
            loc = f"`{f.file}:{f.line}`" if f.file and f.line else (f"`{f.file}`" if f.file else "")
            loc_prefix = f" {loc}:" if loc else ""
            suggestion = f" _(Suggestion: {f.suggestion})_" if f.suggestion else ""
            lines.append(f"- **[{f.severity}]**{loc_prefix} {f.message}{suggestion}")

    if verdict.feedback and verdict.decision == "request_changes":
        lines.extend(["", "#### Rework Instructions", verdict.feedback])

    if verdict.checks_run:
        lines.extend(["", "#### Checks Run"])
        for check in verdict.checks_run:
            lines.append(f"- `{check}`")

    return "\n".join(lines)


@dataclass
class ExternalUATExecutionOutcome:
    """Outcome of running external UAT and enforcing the GitHub merge/rework contract."""

    final_status: StatusLabel
    decision: str
    merged: bool = False
    skipped: bool = False
    reason: str = ""
    settings: ResolvedUATSettings | None = None
    result: ExternalUATRunResult | None = None


def execute_external_uat(
    *,
    config: FactoryConfig,
    target_config: TargetRepoConfig,
    github: GitHubControlPlane,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    audit: AuditStore,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    pr: PullRequestInfo,
    run_id: str,
    iteration: int,
    registry: UATProviderRegistry | None = None,
    provider_override: ExternalUATProvider | None = None,
    cli_provider: str | None = None,
    cli_model: str | None = None,
    cli_effort: str | None = None,
    cli_skill: str | None = None,
    force_enabled: bool = False,
    qa_command_evidence: list[CommandEvidence] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> ExternalUATExecutionOutcome:
    """Run external UAT against `pr` in `handle.worktree_path` and apply the merge/rework contract."""
    settings = resolve_uat_settings(
        factory_uat=config.external_uat,
        target_config=target_config,
        issue_metadata=metadata,
        worktree_path=handle.worktree_path,
        cli_provider=cli_provider,
        cli_model=cli_model,
        cli_effort=cli_effort,
        cli_skill=cli_skill,
        force_enabled=force_enabled,
    )

    if not settings.enabled:
        return ExternalUATExecutionOutcome(
            final_status=StatusLabel.READY_FOR_MERGE,
            decision="skipped",
            skipped=True,
            reason="Automated Merge gate is disabled.",
            settings=settings,
        )

    if settings.require_skill and settings.skill is None:
        logger.info(
            "Skipping Merge gate for #%d: require_skill=true and no Merge skill found in repo.",
            issue.number,
        )
        return ExternalUATExecutionOutcome(
            final_status=StatusLabel.READY_FOR_MERGE,
            decision="skipped",
            skipped=True,
            reason="No repository Merge skill found (require_skill=true); left in status:ready-for-merge.",
            settings=settings,
        )

    changed_files = workspace.get_changed_files(handle)
    diff_text = workspace.get_diff(handle, against_base=True)
    integrity_report = run_diff_integrity_guards(
        diff_text,
        conformance_suites=target_config.conformance_suites,
        ban_production_stubs=target_config.ban_production_stubs,
        worktree_path=handle.worktree_path,
    )
    prompt = build_uat_prompt(
        repo_name=config.target_repo,
        issue=issue,
        metadata=metadata,
        pr=pr,
        changed_files=changed_files,
        diff_text=diff_text,
        target_config=target_config,
        skill=settings.skill,
        qa_command_evidence=qa_command_evidence,
        integrity_report=integrity_report,
    )
    request = ExternalUATRequest(
        repo_name=config.target_repo,
        worktree_path=handle.worktree_path,
        issue=issue,
        metadata=metadata,
        pr=pr,
        diff_text=diff_text,
        changed_files=changed_files,
        target_config=target_config,
        settings=settings,
        prompt=prompt,
    )

    active_registry = registry or default_uat_registry
    try:
        if provider_override is not None:
            provider = provider_override
        else:
            provider_opts = config.external_uat.provider_options(settings.provider)
            provider = active_registry.create(settings.provider, options=provider_opts)

        logger.info(
            "=== Merge Gate: provider=%s model=%s effort=%s skill=%s (issue #%d, PR #%d) ===",
            provider.name,
            provider.normalize_model(settings.model),
            provider.normalize_effort(settings.effort),
            settings.skill.name if settings.skill else "(default)",
            issue.number,
            pr.number,
        )
        result = provider.run_uat(request, on_event=on_event)
    except Exception as exc:  # noqa: BLE001
        err_msg = f"Merge gate provider '{settings.provider}' failed: {exc}"
        logger.error(err_msg)
        model_label = f"{settings.provider}/{settings.model} ({settings.effort})"
        audit.record_role_event(
            run_id=run_id,
            role=RoleName.MERGE,
            model=model_label,
            iteration=iteration,
            decision="error",
            usage=TokenUsage(),
            transcript=[{"role": "system", "content": err_msg}],
            structured_output={
                "error": err_msg,
                "settings": settings.model_dump(mode="json"),
                "integrity_report": integrity_report.model_dump(),
            },
        )
        fallback_status = (
            StatusLabel.NEEDS_HUMAN
            if settings.on_provider_error == "needs_human"
            else StatusLabel.READY_FOR_MERGE
        )
        github.set_status_label(issue.number, fallback_status)
        return ExternalUATExecutionOutcome(
            final_status=fallback_status,
            decision="error",
            reason=err_msg,
            settings=settings,
        )

    verdict = result.verdict
    if not integrity_report.passed:
        # Fail closed: never allow a PR with deterministic conformance carve-outs or production stubs to merge.
        for v in integrity_report.violations:
            verdict.findings.append(
                UATFinding(
                    severity="critical",
                    file=v.file,
                    line=v.line,
                    message=f"[{v.kind}] {v.message}",
                    suggestion=(
                        "Restore full shared conformance test parity across all backends"
                        if v.kind == "conformance_carve_out"
                        else "Replace stubbed production code with a complete implementation"
                    ),
                )
            )
        if verdict.decision == "approve":
            verdict.decision = "request_changes"
            verdict.summary = (
                f"Blocked by deterministic integrity guard ({integrity_report.summary}). "
                + verdict.summary
            ).strip()
        violation_lines = "\n".join(f"- {line}" for line in format_integrity_violations(integrity_report))
        integrity_feedback = (
            "Deterministic conformance/stub integrity violations must be resolved before merge:\n"
            + violation_lines
        )
        verdict.feedback = (
            f"{verdict.feedback}\n\n{integrity_feedback}".strip()
            if verdict.feedback.strip()
            else integrity_feedback
        )

    model_label = f"{result.provider}/{result.model} ({result.effort})"
    transcript: list[dict[str, Any]] = [
        {"role": "user", "content": prompt[:12_000]},
        {
            "role": "assistant",
            "content": result.raw_stdout[:16_000] if result.raw_stdout else verdict.model_dump_json(indent=2),
        },
    ]
    if result.raw_stderr.strip():
        transcript.append({"role": "stderr", "content": result.raw_stderr[:4_000]})

    audit.record_role_event(
        run_id=run_id,
        role=RoleName.MERGE,
        model=model_label,
        iteration=iteration,
        decision=verdict.decision,
        usage=result.usage,
        transcript=transcript,
        structured_output={
            "verdict": verdict.model_dump(),
            "integrity_report": integrity_report.model_dump(),
            "provider": result.provider,
            "model": result.model,
            "effort": result.effort,
            "skill_name": result.skill_name,
            "skill_path": result.skill_path,
            "duration_seconds": result.duration_seconds,
            "conversation_id": result.conversation_id,
            "settings_sources": settings.sources,
        },
    )

    if verdict.decision == "approve":
        merged = False
        merge_error = ""
        if settings.auto_merge:
            try:
                github.merge_pr(
                    pr.number,
                    merge_method=settings.merge_method,
                    commit_title=f"{pr.title} (#{pr.number})",
                    delete_branch=settings.delete_branch_on_merge,
                )
                merged = True
            except Exception as exc:  # noqa: BLE001
                merge_error = str(exc)
                logger.error("Failed to merge approved PR #%d: %s", pr.number, merge_error)

        comment_body = render_uat_pr_comment(
            result,
            merged=merged,
            auto_merge_enabled=settings.auto_merge,
            escalated_reason=f"Merge failed: {merge_error}" if merge_error else "",
        )
        github.add_pr_comment(pr.number, comment_body)

        if merge_error:
            github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
            return ExternalUATExecutionOutcome(
                final_status=StatusLabel.NEEDS_HUMAN,
                decision="approve_merge_failed",
                merged=False,
                reason=f"Merge gate approved PR #{pr.number}, but merge failed: {merge_error}",
                settings=settings,
                result=result,
            )

        if merged:
            github.set_status_label(issue.number, StatusLabel.DONE)
            return ExternalUATExecutionOutcome(
                final_status=StatusLabel.DONE,
                decision="approve",
                merged=True,
                reason=f"Merge gate approved ({model_label}) and merged PR #{pr.number}.",
                settings=settings,
                result=result,
            )

        github.set_status_label(issue.number, StatusLabel.READY_FOR_MERGE)
        return ExternalUATExecutionOutcome(
            final_status=StatusLabel.READY_FOR_MERGE,
            decision="approve",
            merged=False,
            reason=f"Merge gate approved PR #{pr.number} ({model_label}); auto_merge disabled.",
            settings=settings,
            result=result,
        )

    # decision == "request_changes"
    prior_rejections = count_prior_uat_rejections(issue, pr)
    next_round = prior_rejections + 1
    exceeded_rounds = settings.max_uat_rounds > 0 and next_round > settings.max_uat_rounds
    escalated_reason = (
        f"Exceeded max external UAT rework rounds ({settings.max_uat_rounds})"
        if exceeded_rounds
        else ""
    )

    comment_body = render_uat_pr_comment(
        result,
        merged=False,
        auto_merge_enabled=settings.auto_merge,
        escalated_reason=escalated_reason,
    )
    github.add_pr_comment(pr.number, comment_body)

    if exceeded_rounds:
        github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
        return ExternalUATExecutionOutcome(
            final_status=StatusLabel.NEEDS_HUMAN,
            decision="request_changes",
            merged=False,
            reason=f"{escalated_reason}. Last UAT summary: {verdict.summary}",
            settings=settings,
            result=result,
        )

    github.set_status_label(issue.number, StatusLabel.CHANGES_REQUESTED)
    return ExternalUATExecutionOutcome(
        final_status=StatusLabel.CHANGES_REQUESTED,
        decision="request_changes",
        merged=False,
        reason=(
            f"External UAT requested changes (round {next_round}/{settings.max_uat_rounds}, "
            f"{model_label}): {verdict.summary}"
        ),
        settings=settings,
        result=result,
    )
