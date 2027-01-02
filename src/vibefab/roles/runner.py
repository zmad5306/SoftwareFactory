"""Individual execution helpers for all VibeFab roles and specialist reviewers."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

from vibefab.audit import AuditStore
from vibefab.compass import build_symbol_compass
from vibefab.config import (
    DEFAULT_UAT_PROVIDER,
    FactoryConfig,
    GuardrailsConfig,
    ResolvedSandboxConfig,
    TargetRepoConfig,
    resolve_sandbox_config,
    resolve_verification_hygiene,
)
from vibefab.coordination import check_pause_or_cancel, get_current_execution_control
from vibefab.frontier import (
    FrontierProvider,
    FrontierProviderRegistry,
    FrontierTurnRequest,
    default_frontier_registry,
)
from vibefab.github_client import STATUS_COMMENT_MARKERS
from vibefab.integrity import (
    format_integrity_report_markdown,
    format_integrity_violations,
    run_diff_integrity_guards,
)
from vibefab.lessons import (
    DEFAULT_MAX_LESSON_CHARS,
    DEFAULT_MAX_LESSON_ITEMS,
    STANDING_LESSONS_HEADING,
    load_repo_standing_lessons,
    render_standing_lessons_section,
)
from vibefab.llm import (
    LLMGateway,
    ProgressCallback,
    _emit_progress,
    run_structured_role_loop,
)
from vibefab.models import (
    ArchitectOutput,
    BuildStep,
    CodeReviewFinding,
    CodeReviewOutput,
    CommandEvidence,
    DeveloperOutput,
    GitHubIssue,
    InternalUATOutput,
    MergeConflictFile,
    MergeConflictInfo,
    ParsedIssueMetadata,
    ProductOwnerOutput,
    PullRequestInfo,
    QATestOutput,
    ReviewRoutingPlan,
    RoleName,
    SpecialistReviewBundle,
    TokenUsage,
    UIVerificationReport,
)
from vibefab.roles.prompts import ADVERSARIAL_SECURITY_CHECKLIST
from vibefab.safety import (
    CostBudgetTracker,
    EnvironmentToolchainError,
    SafetyViolationError,
    SandboxToolingGapError,
    check_toolchain_preflight,
    compute_failure_fingerprint,
    detect_environment_toolchain_error,
    detect_sandbox_tooling_gap,
    validate_shell_command,
)
from vibefab.skills import ResolvedPhaseSkill, compose_phase_system_prompt
from vibefab.tools import (
    READ_ONLY_TOOLS,
    WRITE_EXEC_TOOLS,
    WorkspaceToolbox,
    build_plan_write_allowlist,
)
from vibefab.ui_verification import (
    format_ui_verification_summary,
    run_ui_verification,
)
from vibefab.verification_hygiene import (
    apply_verification_hygiene,
    format_hygiene_warnings_block,
)
from vibefab.workspace.base import WorkspaceHandle, WorkspaceRunner
from vibefab.workspace.git_worktree import build_command_env

logger = logging.getLogger(__name__)


def resolve_targeted_test_command(raw_command: str, worktree_root: Path) -> str:
    """Validate a Plan-supplied `targeted_test_command` via `validate_shell_command` (fail-safe)."""
    cleaned = (raw_command or "").strip()
    if not cleaned:
        return ""
    try:
        validate_shell_command(cleaned, worktree_root)
    except SafetyViolationError as exc:
        logger.warning(
            "Ignoring unsafe Plan `targeted_test_command` %r (%s); falling back to full test command.",
            cleaned[:160],
            exc,
        )
        return ""
    return cleaned


def format_verification_failures(
    header: str,
    summary: str,
    failures: list[str],
    evidence: list[CommandEvidence],
) -> str:
    """Format deterministic verification failure details concisely for rework or in-loop repair."""
    fail_lines = [f"- {msg}" for msg in failures]
    cmd_details = [
        f"Command `{ev.name}`"
        f"{f' [{ev.test_scope}]' if ev.test_scope else ''}"
        f" failed (exit {ev.exit_code}):\n{ev.stdout[-800:]}\n{ev.stderr[-800:]}"
        for ev in evidence
        if not ev.passed
    ]
    return (
        f"[{header}]\n{summary}\n"
        + "\n".join(fail_lines)
        + ("\n\n" + "\n\n".join(cmd_details) if cmd_details else "")
    )


def _is_missing_cross_target_error(ev: CommandEvidence) -> bool:
    """Detect Rust cross-target verification failures caused by an uninstalled rustup target."""
    if ev.passed:
        return False
    combined = f"{ev.stdout or ''}\n{ev.stderr or ''}".lower()
    return (
        "error[e0463]" in combined
        and "can't find crate for `std`" in combined
        and ("target may not be installed" in combined or "rustup target add" in combined)
    )


def _run_deterministic_checks(
    *,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    target_config: TargetRepoConfig,
    timeout: int,
    role: RoleName,
    event_prefix: str,
    guardrails: GuardrailsConfig | None = None,
    on_event: ProgressCallback | None = None,
    targeted_test_command: str = "",
    sandbox_config: ResolvedSandboxConfig | None = None,
) -> tuple[list[CommandEvidence], list[str], list[str], bool]:
    """Run configured/auto-detected verification commands, analyze hygiene, and check unresolved conflicts."""
    hygiene_cfg = resolve_verification_hygiene(guardrails, target_config)
    effective_sandbox = sandbox_config or getattr(workspace, "sandbox_config", None)
    is_containerized = bool(
        getattr(workspace, "is_containerized", False)
        or (effective_sandbox is not None and getattr(effective_sandbox, "is_containerized", False))
        or getattr(handle, "sandbox_backend", "") in {"docker", "podman"}
    )
    configured_dockerfile = (
        (getattr(effective_sandbox, "dockerfile", "") or "").strip()
        or (
            (target_config.sandbox.dockerfile or "").strip()
            if target_config.sandbox is not None
            else ""
        )
    )
    is_repo_sandbox_dockerfile = is_containerized and bool(configured_dockerfile)

    safe_targeted = (
        resolve_targeted_test_command(targeted_test_command, handle.worktree_path)
        if targeted_test_command
        else ""
    )
    deterministic_steps: list[tuple[str, str, str]] = []
    if target_config.commands.install.strip():
        deterministic_steps.append(("install", target_config.commands.install.strip(), ""))

    has_test_step = False
    full_test_cmd = ""
    for step_name, cmd in target_config.commands.ordered_verification_steps():
        if step_name == "test":
            has_test_step = True
            full_test_cmd = cmd
            if safe_targeted:
                deterministic_steps.append(("test", safe_targeted, "targeted"))
            else:
                deterministic_steps.append(("test", cmd, "full"))
        else:
            deterministic_steps.append((step_name, cmd, ""))

    if safe_targeted and not has_test_step:
        deterministic_steps.append(("test", safe_targeted, "targeted"))

    evidence: list[CommandEvidence] = []
    auto_fmt_done = False
    resume_start_idx = 1

    ctrl = get_current_execution_control()
    if ctrl.resume_checkpoint is not None:
        saved_cp = ctrl.resume_checkpoint.consume(
            "deterministic_checks",
            role=role.value,
            build_step_id=ctrl.active_build_step_id,
        )
        if saved_cp is not None:
            saved_evidence = saved_cp.get("evidence")
            if isinstance(saved_evidence, list):
                import contextlib

                for item in saved_evidence:
                    if isinstance(item, dict):
                        with contextlib.suppress(Exception):
                            evidence.append(CommandEvidence.model_validate(item))
            auto_fmt_done = bool(saved_cp.get("auto_fmt_done", False))
            resume_start_idx = max(1, int(saved_cp.get("next_index", 1)))
            logger.info(
                "[%s] resuming deterministic checks from durable pause checkpoint "
                "(auto_fmt_done=%s, next_index=%d/%d, restored_evidence=%d)",
                role.value,
                auto_fmt_done,
                resume_start_idx,
                len(deterministic_steps),
                len(evidence),
            )

    def _build_check_checkpoint(*, next_idx: int, fmt_done: bool) -> dict[str, Any]:
        return {
            "checkpoint_kind": "deterministic_checks",
            "role": role.value,
            "event_prefix": event_prefix,
            "auto_fmt_done": bool(fmt_done),
            "next_index": int(next_idx),
            "evidence": [ev.model_dump() for ev in evidence],
        }

    auto_fmt_enabled = guardrails.auto_format_before_lint if guardrails is not None else True
    is_writable_build_role = role in {
        RoleName.BUILD,
        RoleName.DEVELOPER,
        RoleName.FALLBACK_UNBLOCK,
    }
    if (
        not auto_fmt_done
        and is_writable_build_role
        and auto_fmt_enabled
        and any(step_name == "lint" for step_name, _, _ in deterministic_steps)
    ):
        fmt_cmd = target_config.commands.resolve_format_command()
        if fmt_cmd:
            check_pause_or_cancel(
                stage=role.value,
                detail=f"Paused before auto-format ({role.value})",
                turn_checkpoint_fn=lambda: _build_check_checkpoint(next_idx=1, fmt_done=False),
            )
            try:
                fmt_ev = workspace.run_command(
                    handle,
                    command=fmt_cmd,
                    name="format",
                    timeout_seconds=min(timeout, 60),
                )
                logger.info(
                    "[%s] Auto-format `%s` finished (exit=%d, %.2fs)",
                    role.value,
                    fmt_cmd,
                    fmt_ev.exit_code,
                    fmt_ev.duration_seconds,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("[%s] Best-effort auto-format `%s` skipped: %s", role.value, fmt_cmd, exc)
        auto_fmt_done = True

    total_cmds = len(deterministic_steps)
    for idx, (step_name, cmd, scope) in enumerate(deterministic_steps, start=1):
        if idx < resume_start_idx:
            continue

        def _make_step_cp(step_index: int = idx) -> dict[str, Any]:
            return _build_check_checkpoint(next_idx=step_index, fmt_done=True)

        check_pause_or_cancel(
            stage=role.value,
            detail=f"Paused before {step_name} verification check ({idx}/{total_cmds})",
            turn_checkpoint_fn=_make_step_cp,
        )
        _emit_progress(
            on_event,
            f"{event_prefix}_started",
            role=role.value,
            name=step_name,
            command=cmd,
            test_scope=scope,
            index=idx,
            total=total_cmds,
        )
        ev = workspace.run_command(handle, command=cmd, name=step_name, timeout_seconds=timeout)
        non_blocking_gap_dict: dict[str, Any] | None = None
        if (
            scope == "targeted"
            and not ev.passed
            and _is_missing_cross_target_error(ev)
            and full_test_cmd
            and full_test_cmd != cmd
        ):
            targeted_gap = detect_sandbox_tooling_gap(ev, dockerfile_path=configured_dockerfile)
            if targeted_gap is not None:
                non_blocking_gap_dict = {
                    **targeted_gap.model_dump(),
                    "blocking": False,
                    "source_command": cmd,
                    "step_name": step_name,
                }
                _emit_progress(
                    on_event,
                    "sandbox_tooling_gap_detected",
                    role=role.value,
                    blocking=False,
                    step_name=step_name,
                    command=cmd,
                    dockerfile=configured_dockerfile,
                    gap=non_blocking_gap_dict,
                )
            logger.warning(
                "[%s] Plan targeted_test_command `%s` failed due to uninstalled cross-compilation "
                "target; falling back to repo test command `%s`.",
                role.value,
                cmd,
                full_test_cmd,
            )
            ev = workspace.run_command(
                handle, command=full_test_cmd, name=step_name, timeout_seconds=timeout
            )
            scope = "full"
        if non_blocking_gap_dict is not None:
            ev.sandbox_tooling_gap = non_blocking_gap_dict
        if scope in {"targeted", "full"}:
            ev.test_scope = scope  # type: ignore[assignment]
        apply_verification_hygiene(ev, hygiene_cfg)
        evidence.append(ev)
        _emit_progress(
            on_event,
            f"{event_prefix}_completed",
            role=role.value,
            name=ev.name,
            command=ev.command,
            test_scope=ev.test_scope,
            index=idx,
            total=total_cmds,
            exit_code=ev.exit_code,
            passed=ev.passed,
            duration_seconds=ev.duration_seconds,
            hygiene_warnings=list(ev.hygiene_warnings),
            slow_tests=list(ev.slow_tests),
            sandbox_tooling_gap=ev.sandbox_tooling_gap,
        )
        tooling_gap = detect_sandbox_tooling_gap(ev, dockerfile_path=configured_dockerfile)
        if tooling_gap is not None and is_repo_sandbox_dockerfile:
            blocking_gap_dict = {
                **tooling_gap.model_dump(),
                "blocking": True,
                "source_command": ev.command,
                "step_name": step_name,
            }
            ev.sandbox_tooling_gap = blocking_gap_dict
            _emit_progress(
                on_event,
                "sandbox_tooling_gap_detected",
                role=role.value,
                blocking=True,
                step_name=step_name,
                command=ev.command,
                dockerfile=configured_dockerfile,
                gap=blocking_gap_dict,
            )
            detail = (ev.stderr or ev.stdout).strip()[:400]
            detail_suffix = f"\nOutput snippet: {detail}" if detail else ""
            raise SandboxToolingGapError(
                f"[Sandbox Tooling Gap] `{configured_dockerfile}` is missing `{tooling_gap.missing_item}` "
                f"during `{step_name}` (`{ev.command}`, exit {ev.exit_code}): {tooling_gap.summary} "
                f"Suggested install: `{tooling_gap.suggested_install}`.{detail_suffix}",
                gap=tooling_gap,
                dockerfile_path=configured_dockerfile,
            )
        toolchain_diagnosis = detect_environment_toolchain_error(ev)
        if toolchain_diagnosis is not None:
            detail = (ev.stderr or ev.stdout).strip()[:400]
            detail_suffix = f"\nOutput snippet: {detail}" if detail else ""
            raise EnvironmentToolchainError(
                f"Environment toolchain error during `{step_name}` (`{ev.command}`, exit {ev.exit_code}): "
                f"{toolchain_diagnosis}.{detail_suffix}",
                sandbox_tooling_gap=tooling_gap,
            )

    unresolved = workspace.find_unresolved_conflicts(handle)
    failed_cmds = [ev for ev in evidence if not ev.passed]
    failures = [
        f"Command `{ev.name}`{f' [{ev.test_scope}]' if ev.test_scope else ''} "
        f"(`{ev.command}`) exited with code {ev.exit_code}"
        for ev in failed_cmds
    ]
    if hygiene_cfg.strict_verification_hygiene:
        for ev in evidence:
            for warning in ev.hygiene_warnings:
                failures.append(f"[Verification Hygiene] {warning}")
    if unresolved:
        failures.append(f"Unresolved merge conflicts remain in: {', '.join(unresolved)}")

    return evidence, failures, unresolved, (not failures)


def _format_external_feedback(
    issue: GitHubIssue,
    existing_pr: PullRequestInfo | None,
) -> str:
    """Collect non-factory comments from the issue and open PR (out-of-band review feedback)."""
    lines: list[str] = []
    for comment in issue.comments:
        if any(marker in comment.body for marker in STATUS_COMMENT_MARKERS):
            continue
        lines.append(f"[Issue comment by {comment.author}]:\n{comment.body}")
    if existing_pr is not None:
        for comment in existing_pr.comments:
            if any(marker in comment.body for marker in STATUS_COMMENT_MARKERS):
                continue
            lines.append(f"[PR #{existing_pr.number} comment by {comment.author}]:\n{comment.body}")
    return "\n\n".join(lines) if lines else "(no external feedback comments)"


def _format_conflict_block(conflict_info: MergeConflictInfo | None) -> str:
    if conflict_info is None or not conflict_info.has_conflicts:
        return "None."
    counts_detail = (
        f" ({conflict_info.total_hunks} hunk(s), {conflict_info.total_conflict_lines} line(s))"
        if conflict_info.total_hunks > 0
        else ""
    )
    parts = [
        f"Git merge with `origin/{conflict_info.base_branch}` produced conflicts in "
        f"{len(conflict_info.conflicting_files)} file(s){counts_detail}.",
    ]
    if conflict_info.auto_resolved_files:
        parts.append(
            "Auto-resolved mechanical lockfile(s): "
            + ", ".join(f"`{p}`" for p in conflict_info.auto_resolved_files)
        )
    if conflict_info.main_recent_commits:
        parts.append(
            f"Recent commits on `origin/{conflict_info.base_branch}`:\n{conflict_info.main_recent_commits}"
        )
    for cf in conflict_info.conflicting_files:
        file_meta = (
            f" ({cf.hunk_count} hunk(s), {cf.conflict_lines} line(s))"
            if cf.hunk_count > 0
            else ""
        )
        parts.append(f"### Conflicting file: `{cf.path}`{file_meta}\n```\n{cf.content_snippet[:3000]}\n```")
    return "\n\n".join(parts)


def _format_repo_instructions(source_name: str, instructions: str) -> str:
    if not instructions:
        return ""
    return f"## Repository Agent Instructions (`{source_name}`)\n{instructions}\n\n"


def _resolve_standing_lessons_block(
    config: FactoryConfig,
    worktree_path: Path | None,
    *,
    standing_lessons: str | None = None,
) -> str:
    """Load and render compact repo standing lessons (capped to configured max_chars/max_items)."""
    lessons_cfg = getattr(config, "lessons", None)
    max_items = (
        int(lessons_cfg.max_items)
        if lessons_cfg is not None
        else DEFAULT_MAX_LESSON_ITEMS
    )
    max_chars = (
        int(lessons_cfg.max_chars)
        if lessons_cfg is not None
        else DEFAULT_MAX_LESSON_CHARS
    )
    if standing_lessons is not None:
        cleaned = standing_lessons.strip()
        if not cleaned:
            return ""
        if cleaned.startswith(STANDING_LESSONS_HEADING):
            return f"{cleaned}\n\n"
        if len(cleaned) > max_chars:
            cleaned = cleaned[: max(1, max_chars - 1)].rstrip(" ,;:-") + "…"
        return f"{STANDING_LESSONS_HEADING}\n{cleaned}\n\n"

    if lessons_cfg is not None and not lessons_cfg.enabled:
        return ""

    try:
        items = load_repo_standing_lessons(
            config.state_dir,
            config.target_repo,
            repo_path=worktree_path,
            max_items=max_items,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not load standing repo lessons for %s: %s", config.target_repo, exc)
        return ""
    return render_standing_lessons_section(items, max_items=max_items, max_chars=max_chars)


def run_product_owner(
    gateway: LLMGateway,
    config: FactoryConfig,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    budget: CostBudgetTracker,
    on_event: ProgressCallback | None = None,
    phase_skill: ResolvedPhaseSkill | None = None,
) -> tuple[ProductOwnerOutput, list[dict[str, Any]], TokenUsage]:
    role = RoleName.PRODUCT_OWNER
    toolbox = WorkspaceToolbox(
        workspace=workspace,
        handle=handle,
        allowed_tools=READ_ONLY_TOOLS,
        command_timeout_seconds=config.guardrails.command_timeout_seconds,
    )
    user_prompt = (
        f"# Issue #{issue.number}: {issue.title}\n"
        f"Priority: {metadata.priority.label}\n"
        f"Declared Dependencies: {metadata.depends_on}\n"
        f"Parsed Acceptance Criteria:\n"
        + ("\n".join(f"- {c}" for c in metadata.acceptance_criteria) or "(none explicitly listed)")
        + f"\n\n## Issue Body\n{issue.body}\n\n"
        f"## Comments\n{_format_external_feedback(issue, None)}\n\n"
        "Inspect repository docs if helpful, then output your Product Owner JSON."
    )
    output, transcript, usage = run_structured_role_loop(
        gateway=gateway,
        role=role,
        model_config=config.role_config(role),
        system_prompt=compose_phase_system_prompt(role, phase_skill),
        user_prompt=user_prompt,
        budget=budget,
        schema_cls=ProductOwnerOutput,
        toolbox=toolbox,
        on_event=on_event,
    )
    if not output.acceptance_criteria and metadata.acceptance_criteria:
        output.acceptance_criteria = list(metadata.acceptance_criteria)
    return output, transcript, usage


def run_architect(
    gateway: LLMGateway,
    config: FactoryConfig,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    target_config: TargetRepoConfig,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    po_output: ProductOwnerOutput | None,
    existing_pr: PullRequestInfo | None,
    conflict_info: MergeConflictInfo | None,
    is_rework: bool,
    budget: CostBudgetTracker,
    repo_instructions_source: str = "",
    repo_instructions: str = "",
    parent_story_context: str = "",
    on_event: ProgressCallback | None = None,
    phase_skill: ResolvedPhaseSkill | None = None,
    standing_lessons: str | None = None,
) -> tuple[ArchitectOutput, list[dict[str, Any]], TokenUsage]:
    role = RoleName.ARCHITECT
    toolbox = WorkspaceToolbox(
        workspace=workspace,
        handle=handle,
        allowed_tools=READ_ONLY_TOOLS,
        command_timeout_seconds=config.guardrails.command_timeout_seconds,
    )
    ac_list = (
        po_output.acceptance_criteria
        if (po_output is not None and po_output.acceptance_criteria)
        else metadata.acceptance_criteria
    )
    current_diff = workspace.get_diff(handle, against_base=True)[:8000] if is_rework else ""
    standing_lessons_block = _resolve_standing_lessons_block(
        config,
        handle.worktree_path,
        standing_lessons=standing_lessons,
    )
    user_prompt = (
        f"# Issue #{issue.number}: {issue.title}\n"
        f"Mode: {'REWORK (status:changes-requested)' if is_rework else 'NEW IMPLEMENTATION'}\n"
        f"Detected Stack: {target_config.stack} (source: {target_config.source})\n"
        f"Verification Commands: {json.dumps(target_config.commands.model_dump())}\n"
        f"Protected Paths: {json.dumps(target_config.protected_paths)}\n\n"
        + _format_repo_instructions(repo_instructions_source, repo_instructions)
        + standing_lessons_block
        + (f"{parent_story_context.strip()}\n\n" if parent_story_context.strip() else "")
        + "## Acceptance Criteria\n"
        + ("\n".join(f"- {c}" for c in ac_list) or "(derive from issue body)")
        + f"\n\n## Issue Body\n{issue.body}\n\n"
        f"## Out-of-Band Review Feedback\n{_format_external_feedback(issue, existing_pr)}\n\n"
        + (
            f"## Git Merge Conflicts from Syncing `{handle.base_branch}`\n{_format_conflict_block(conflict_info)}\n\n"
            if (conflict_info is not None and conflict_info.has_conflicts)
            else ""
        )
        + (
            f"## Current Branch Diff (truncated)\n```diff\n{current_diff}\n```\n\n"
            if current_diff
            else ""
        )
        + (
            "## Rework Decomposition Guidance\n"
            "If the review feedback above spans **4+ distinct findings or 4+ files** across "
            "multiple layers (e.g., SQL schema/types → core logic/backends → conformance/unit tests), "
            "break the rework into **2–4 sequential `build_steps`** where each step leaves the "
            "workspace compiling and passes its `targeted_test_command`. That lets local Build "
            "checkpoint each group of fixes in a fresh context window instead of running out of turns.\n\n"
            if is_rework
            else ""
        )
        + "Inspect the repository files as needed, check for missing code prerequisites, and output your Architect JSON."
    )
    return run_structured_role_loop(
        gateway=gateway,
        role=role,
        model_config=config.role_config(role),
        system_prompt=compose_phase_system_prompt(role, phase_skill),
        user_prompt=user_prompt,
        budget=budget,
        schema_cls=ArchitectOutput,
        toolbox=toolbox,
        on_event=on_event,
    )


def architect_output_json_schema() -> dict[str, Any]:
    """Strict JSON Schema for Frontier Plan (`ArchitectOutput`) handoffs."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "decision",
            "plan_summary",
            "files_to_modify",
            "test_plan",
            "build_brief",
            "targeted_test_command",
            "build_steps",
            "risk_surfaces",
            "conflict_resolution_strategy",
            "blocked_reason",
            "missing_prerequisites",
            "scope_issues",
            "suggested_splits",
        ],
        "properties": {
            "decision": {"type": "string", "enum": ["proceed", "blocked", "needs_rescope"]},
            "plan_summary": {"type": "string"},
            "files_to_modify": {"type": "array", "items": {"type": "string"}},
            "test_plan": {"type": "array", "items": {"type": "string"}},
            "build_brief": {"type": "array", "items": {"type": "string"}},
            "targeted_test_command": {"type": "string"},
            "build_steps": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "step_id",
                        "title",
                        "goal",
                        "files_to_modify",
                        "invariants",
                        "targeted_test_command",
                        "estimated_loc",
                    ],
                    "properties": {
                        "step_id": {"type": "string"},
                        "title": {"type": "string"},
                        "goal": {"type": "string"},
                        "files_to_modify": {"type": "array", "items": {"type": "string"}},
                        "invariants": {"type": "array", "items": {"type": "string"}},
                        "targeted_test_command": {"type": "string"},
                        "estimated_loc": {"type": ["integer", "null"]},
                    },
                },
            },
            "risk_surfaces": {"type": "array", "items": {"type": "string"}},
            "conflict_resolution_strategy": {"type": "string"},
            "blocked_reason": {"type": "string"},
            "missing_prerequisites": {"type": "array", "items": {"type": "string"}},
            "scope_issues": {"type": "array", "items": {"type": "string"}},
            "suggested_splits": {"type": "array", "items": {"type": "string"}},
        },
    }


def build_frontier_plan_prompt(
    *,
    repo_name: str,
    target_config: TargetRepoConfig,
    handle: WorkspaceHandle,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    po_output: ProductOwnerOutput | None,
    existing_pr: PullRequestInfo | None,
    conflict_info: MergeConflictInfo | None,
    is_rework: bool,
    current_diff: str = "",
    repo_instructions_source: str = "",
    repo_instructions: str = "",
    parent_story_context: str = "",
    phase_skill: ResolvedPhaseSkill | None = None,
    standing_lessons: str = "",
) -> str:
    """Build a read-only Frontier Plan prompt emitting exact `ArchitectOutput` JSON for local Build."""
    ac_list = (
        po_output.acceptance_criteria
        if (po_output is not None and po_output.acceptance_criteria)
        else metadata.acceptance_criteria
    )
    sections: list[str] = [
        f"# Frontier Plan Phase — `{repo_name}` Issue #{issue.number}: {issue.title}",
        "You are the **Planner** in a Planner-vs-Worker architecture. Operate strictly **read-only** "
        "in the worktree (do NOT modify files, run `git commit`, or run `git push`). Inspect the exact "
        "codebase types, traits, modules, and tests so the downstream **local Build worker** can "
        "implement the change cleanly on the first pass without signature hunting or scope drift.",
        f"Mode: {'REWORK (status:changes-requested)' if is_rework else 'NEW IMPLEMENTATION'}\n"
        f"Detected Stack: {target_config.stack} (source: {target_config.source})\n"
        f"Verification Commands: {json.dumps(target_config.commands.model_dump())}\n"
        f"Protected Paths: {json.dumps(target_config.protected_paths)}\n"
        f"Conformance Suites (DO NOT carve out): {json.dumps(target_config.conformance_suites)}",
    ]
    if repo_instructions.strip():
        sections.append(
            _format_repo_instructions(repo_instructions_source or "AGENTS.md", repo_instructions).strip()
        )
    if standing_lessons.strip():
        sections.append(standing_lessons.strip())
    if phase_skill is not None and phase_skill.instructions.strip():
        sections.append(
            f"## Repository Plan Skill (`{phase_skill.name}`)\n{phase_skill.instructions.strip()}"
        )
    if parent_story_context.strip():
        sections.append(parent_story_context.strip())
    sections.append(
        "## Acceptance Criteria\n"
        + ("\n".join(f"- {c}" for c in ac_list) or "(derive from issue body)")
        + f"\n\n## Issue Body\n{issue.body or '(empty)'}"
    )
    feedback_section = f"## Out-of-Band Review Feedback\n{_format_external_feedback(issue, existing_pr)}"
    if conflict_info is not None and conflict_info.has_conflicts:
        feedback_section += (
            f"\n\n## Git Merge Conflicts from Syncing `{handle.base_branch}`\n"
            f"{_format_conflict_block(conflict_info)}"
        )
    sections.append(feedback_section)
    if current_diff.strip():
        sections.append(f"## Current Branch Diff (truncated)\n```diff\n{current_diff[:8000]}\n```")

    schema_json = json.dumps(architect_output_json_schema(), indent=2)
    sections.append(
        "## Planning Directives & Required Structured Output\n"
        "1. Keep `files_to_modify` exact and minimal — Build will enforce it as a hard write allowlist "
        "(alongside same-crate `tests/` files, excluding shared conformance suites unless explicitly listed).\n"
        "2. Populate `build_brief` with 3-6 crisp, concrete directives for local Build (exact file/symbol "
        "names, helper functions to reuse, invariants, and gotchas).\n"
        "3. Populate `targeted_test_command` with a fast, safe crate/module-scoped test command for Build's "
        "inner loop (e.g. `cargo test -p veil-server auth_routes` or `pytest tests/test_router.py -q`), "
        "or `\"\"` if no scoped subset applies. Only reference tools or cross-compile `--target <triple>` "
        "flags actually installed in the sandbox (inspect `.vibefab/Dockerfile` before emitting `--target`).\n"
        "4. **Multi-Step Seam Decomposition (`build_steps`):**\n"
        "   - Leave `build_steps` empty (`[]`) ONLY for truly small, single-concern changes (1-3 small files, ~<=300 LOC total).\n"
        "   - **MANDATORY:** Whenever an issue (including `[Fix]` issues and PR reworks) touches **4+ files**, OR spans "
        "multiple concerns across large existing files (e.g., 1,000+ line HTTP router + OpenAPI schema + integration tests), "
        "you **MUST** decompose it into **2-6 sequential seam-aligned `build_steps`** (~1-4 files, ~150-400 LOC per step), "
        "ordered from foundational schema/types/helpers -> core logic/backends -> HTTP/wiring & conformance/integration tests. "
        "Each step executes in a **fresh local context** on the same branch, MUST leave the workspace compiling and passing "
        "its `targeted_test_command`, and every step file MUST appear in top-level `files_to_modify`.\n"
        "5. Tag `risk_surfaces` accurately (e.g. `security`, `crypto`, `auth`, `keystore`, `protocol`, "
        "`session`, `concurrency`, `ui`).\n"
        "6. **Rescope vs Blocked (Critical):**\n"
        "   - Return `decision: \"needs_rescope\"` (with `scope_issues` and 2-6 ordered `suggested_splits`) "
        "when this User Story spans multiple unbuilt crates/subsystems or protected CI/config surfaces that "
        "belong to this story itself and need to be sliced into ordered child `[Story]` PRs (instead of "
        "dead-ending it in `blocked`).\n"
        "   - Return `decision: \"blocked\"` ONLY when this issue genuinely depends on a separate open "
        "prerequisite issue outside its scope, missing external credentials, or contradictory requirements "
        "(never for missing third-party packages).\n\n"
        "Respond ONLY with a single JSON object conforming to this schema:\n"
        f"```json\n{schema_json}\n```"
    )
    return "\n\n---\n\n".join(sections)


def run_frontier_architect(
    *,
    config: FactoryConfig,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    target_config: TargetRepoConfig,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    po_output: ProductOwnerOutput | None,
    existing_pr: PullRequestInfo | None,
    conflict_info: MergeConflictInfo | None,
    is_rework: bool,
    model_override: str = "",
    effort_override: str = "",
    provider_name_override: str | None = None,
    repo_instructions_source: str = "",
    repo_instructions: str = "",
    parent_story_context: str = "",
    phase_skill: ResolvedPhaseSkill | None = None,
    frontier_registry: FrontierProviderRegistry | None = None,
    provider_override: FrontierProvider | None = None,
    on_event: ProgressCallback | None = None,
    standing_lessons: str | None = None,
) -> tuple[ArchitectOutput, list[dict[str, Any]], TokenUsage, str]:
    """Execute a single read-only Frontier Plan turn returning `(ArchitectOutput, transcript, usage, model_label)`."""
    current_diff = workspace.get_diff(handle, against_base=True)[:8000] if is_rework else ""
    standing_lessons_block = _resolve_standing_lessons_block(
        config,
        handle.worktree_path,
        standing_lessons=standing_lessons,
    )
    prompt = build_frontier_plan_prompt(
        repo_name=config.target_repo,
        target_config=target_config,
        handle=handle,
        issue=issue,
        metadata=metadata,
        po_output=po_output,
        existing_pr=existing_pr,
        conflict_info=conflict_info,
        is_rework=is_rework,
        current_diff=current_diff,
        repo_instructions_source=repo_instructions_source,
        repo_instructions=repo_instructions,
        parent_story_context=parent_story_context,
        phase_skill=phase_skill,
        standing_lessons=standing_lessons_block,
    )

    provider_name = (
        provider_name_override
        or config.router.frontier_plan_provider
        or config.refinement.provider
        or config.external_uat.provider
        or DEFAULT_UAT_PROVIDER
    )
    registry = frontier_registry or default_frontier_registry
    if provider_override is not None:
        provider = provider_override
    else:
        provider_opts = config.refinement.provider_options(provider_name)
        provider = registry.create(provider_name, options=provider_opts)

    resolved_model = provider.normalize_model(model_override or config.refinement.model)
    resolved_effort = provider.normalize_effort(effort_override or "medium")
    _emit_progress(
        on_event,
        "frontier_plan_started",
        role=RoleName.PLAN.value,
        provider=provider.name,
        model=resolved_model,
        effort=resolved_effort,
    )

    request = FrontierTurnRequest(
        prompt=prompt,
        worktree_path=handle.worktree_path,
        model=resolved_model,
        effort=resolved_effort,
        json_schema=architect_output_json_schema(),
        required_keys=("decision", "plan_summary", "files_to_modify"),
        timeout_seconds=config.router.frontier_plan_timeout_seconds,
        read_only=True,
        skill_name=phase_skill.name if phase_skill is not None else "",
        skill_path=(phase_skill.path or "") if phase_skill is not None else "",
        repo_name=config.target_repo,
        stage=RoleName.PLAN.value,
    )
    result = provider.run_turn(request, on_event=on_event)
    output = ArchitectOutput.model_validate(result.payload)
    model_label = f"{result.provider}/{result.model} ({result.effort})"
    transcript: list[dict[str, Any]] = [
        {"role": "user", "content": prompt[:12_000]},
        {
            "role": "assistant",
            "content": (
                result.raw_text[:16_000]
                if result.raw_text
                else json.dumps(result.payload, indent=2)
            ),
        },
    ]
    if result.raw_stderr.strip():
        transcript.append({"role": "stderr", "content": result.raw_stderr[:4_000]})
    return output, transcript, result.usage, model_label


def _format_existing_worktree_block(
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    previous_developer_output: DeveloperOutput | None,
) -> str:
    """Summarize already-present worktree changes so fresh-context retries fix in-place."""
    lines = [
        "## Existing Worktree State (DO NOT Start Over)",
        "Your previous implementation is ALREADY on disk in this worktree. "
        "Do NOT start over or rewrite working files from scratch — inspect only the files "
        "relevant to the feedback below and make targeted fixes.",
    ]
    if previous_developer_output is not None:
        if previous_developer_output.summary:
            lines.append(f"- **Previous Developer Summary:** {previous_developer_output.summary}")
        if previous_developer_output.notes:
            lines.append(f"- **Previous Notes:** {previous_developer_output.notes[:600]}")

    changed_files = workspace.get_changed_files(handle)
    if changed_files:
        preview = ", ".join(f"`{p}`" for p in changed_files[:40])
        if len(changed_files) > 40:
            preview += f" (+{len(changed_files) - 40} more)"
        lines.append(f"- **Files Already Modified/Created in Worktree:** {preview}")
    else:
        status_text = workspace.get_status(handle)
        if status_text:
            lines.append(f"- **Git Status:**\n```\n{status_text[:1500]}\n```")

    return "\n".join(lines) + "\n\n"


def _get_branch_diff_stat(worktree_path: Path, base_branch: str) -> str:
    """Return compact `git diff --stat <base>..HEAD` output (empty string if unavailable)."""
    candidates = [f"origin/{base_branch}..HEAD", f"{base_branch}..HEAD"]
    for rev_range in candidates:
        try:
            proc = subprocess.run(
                ["git", "diff", "--stat", rev_range],
                cwd=worktree_path,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()[:2500]
        except Exception:  # noqa: BLE001
            continue
    return ""


def _format_multi_step_progress_block(
    *,
    active_step: BuildStep,
    step_index: int,
    total_steps: int,
    completed_steps: list[BuildStep],
    upcoming_steps: list[BuildStep],
    diff_stat: str = "",
) -> str:
    """Render concise Multi-Step Build Progress block for fresh-context local Build execution."""
    lines: list[str] = [
        f"## Multi-Step Build Progress (Step {step_index + 1}/{total_steps}: {active_step.title})",
        "You are executing ONE focused seam step in a fresh local context on the shared feature branch.",
        "Focus ONLY on the active step below — do NOT prematurely implement upcoming steps and do NOT break earlier completed steps.",
    ]
    if completed_steps:
        lines.append("\n### Completed Steps (Already Checkpointed on Branch)")
        for step in completed_steps:
            files_preview = ", ".join(f"`{f}`" for f in step.files_to_modify[:6])
            suffix = f" ({files_preview})" if files_preview else ""
            lines.append(f"- ✓ `{step.step_id}`: {step.title}{suffix}")
        if diff_stat.strip():
            lines.append(f"\nCompleted-step diff summary (`git diff --stat`):\n```\n{diff_stat.strip()}\n```")

    lines.append(f"\n### Active Step: ▶ `{active_step.step_id}` — {active_step.title}")
    lines.append(f"- **Goal:** {active_step.goal}")
    if active_step.files_to_modify:
        lines.append(
            "- **Allowed Step Files:** "
            + ", ".join(f"`{f}`" for f in active_step.files_to_modify)
        )
    if active_step.invariants:
        lines.append("- **Step Invariants:**")
        for inv in active_step.invariants:
            if inv and inv.strip():
                lines.append(f"  - {inv.strip()}")
    if active_step.targeted_test_command.strip():
        lines.append(f"- **Step Verification Command:** `{active_step.targeted_test_command.strip()}`")

    if upcoming_steps:
        lines.append("\n### Upcoming Steps (DO NOT Implement Yet)")
        for step in upcoming_steps:
            lines.append(f"- ○ `{step.step_id}`: {step.title}")

    return "\n".join(lines) + "\n\n"


def run_developer(
    gateway: LLMGateway,
    config: FactoryConfig,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    target_config: TargetRepoConfig,
    issue: GitHubIssue,
    po_output: ProductOwnerOutput | None,
    architect_output: ArchitectOutput,
    conflict_info: MergeConflictInfo | None,
    rework_feedback: str,
    rework_cycle: int,
    budget: CostBudgetTracker,
    repo_instructions_source: str = "",
    repo_instructions: str = "",
    parent_story_context: str = "",
    on_event: ProgressCallback | None = None,
    dev_retry_cycle: int = 0,
    previous_developer_output: DeveloperOutput | None = None,
    phase_skill: ResolvedPhaseSkill | None = None,
    active_build_step: BuildStep | None = None,
    build_step_index: int = 0,
    total_build_steps: int = 0,
    completed_build_steps: list[BuildStep] | None = None,
    upcoming_build_steps: list[BuildStep] | None = None,
    standing_lessons: str | None = None,
) -> tuple[DeveloperOutput, list[dict[str, Any]], TokenUsage]:
    role = RoleName.DEVELOPER
    timeout = min(
        config.guardrails.command_timeout_seconds,
        target_config.timeouts.command_seconds,
    )

    # Preflight-check execution environment before spending Developer LLM tokens.
    if getattr(workspace, "is_containerized", False):
        preflight_fn = getattr(workspace, "preflight", None)
        if callable(preflight_fn):
            preflight_fn(repo_path=handle.worktree_path)
    else:
        missing_tools = check_toolchain_preflight(
            target_config.commands,
            env_path=build_command_env().get("PATH"),
        )
        if missing_tools:
            raise EnvironmentToolchainError(
                "Environment toolchain preflight failed — required executable(s) not found on PATH: "
                + "; ".join(missing_tools)
                + ". Install the missing toolchain or add it to PATH on the VibeFab host."
            )

    completed_steps_list = list(completed_build_steps or [])
    upcoming_steps_list = list(upcoming_build_steps or [])
    step_files = (
        list(active_build_step.files_to_modify)
        if (active_build_step is not None and active_build_step.files_to_modify)
        else list(architect_output.files_to_modify)
    )

    effective_conflict_info: MergeConflictInfo | None = None
    if conflict_info is not None and conflict_info.has_conflicts:
        live_unresolved = workspace.find_unresolved_conflicts(handle)
        if live_unresolved:
            live_set = set(live_unresolved)
            remaining_files = [
                cf for cf in conflict_info.conflicting_files if cf.path in live_set
            ]
            if remaining_files:
                effective_conflict_info = conflict_info.model_copy(
                    update={"conflicting_files": remaining_files}
                )
            else:
                effective_conflict_info = conflict_info.model_copy(
                    update={
                        "conflicting_files": [
                            MergeConflictFile(path=p) for p in live_unresolved
                        ]
                    }
                )

    allowed_write_paths: list[str] | None = None
    allowed_write_globs: list[str] | None = None
    denied_write_globs: list[str] | None = None
    if config.guardrails.enforce_plan_file_allowlist and step_files:
        conflict_paths = (
            [cf.path for cf in effective_conflict_info.conflicting_files]
            if effective_conflict_info is not None and effective_conflict_info.has_conflicts
            else []
        )
        allowed_write_paths, allowed_write_globs, denied_write_globs = build_plan_write_allowlist(
            step_files,
            test_plan=None if active_build_step is not None else architect_output.test_plan,
            conformance_suites=target_config.conformance_suites,
            extra_allowed_paths=conflict_paths,
        )

    toolbox = WorkspaceToolbox(
        workspace=workspace,
        handle=handle,
        allowed_tools=WRITE_EXEC_TOOLS,
        command_timeout_seconds=timeout,
        allowed_write_paths=allowed_write_paths,
        allowed_write_globs=allowed_write_globs,
        denied_write_globs=denied_write_globs,
    )
    ac_list = po_output.acceptance_criteria if po_output is not None else []
    is_continuation = (
        rework_cycle > 0
        or dev_retry_cycle > 0
        or bool(rework_feedback.strip())
        or previous_developer_output is not None
    )
    existing_worktree_block = (
        _format_existing_worktree_block(workspace, handle, previous_developer_output)
        if is_continuation
        else ""
    )
    build_brief_lines = [b.strip() for b in architect_output.build_brief if b and b.strip()]
    build_brief_block = (
        "## Issue-Specific Build Brief (Compiled by Plan)\n"
        + "\n".join(f"- {item}" for item in build_brief_lines)
        + "\n\n"
        if build_brief_lines
        else ""
    )

    multi_step_block = ""
    if active_build_step is not None:
        eff_total = max(total_build_steps, build_step_index + 1)
        diff_stat = (
            _get_branch_diff_stat(handle.worktree_path, handle.base_branch)
            if completed_steps_list
            else ""
        )
        multi_step_block = _format_multi_step_progress_block(
            active_step=active_build_step,
            step_index=build_step_index,
            total_steps=eff_total,
            completed_steps=completed_steps_list,
            upcoming_steps=upcoming_steps_list,
            diff_stat=diff_stat,
        )

    # Recompute Symbol Compass live from the worktree. For multi-step builds, prioritize the active
    # step's files first and include files written by earlier completed steps so Step i sees newly
    # authored structs, traits, and functions immediately.
    if active_build_step is not None:
        completed_step_files: list[str] = [
            f
            for s in completed_steps_list
            for f in s.files_to_modify
            if str(f).strip()
        ]
        compass_files = list(dict.fromkeys([*step_files, *completed_step_files]))
    else:
        compass_files = list(architect_output.files_to_modify)

    symbol_compass = build_symbol_compass(
        handle.worktree_path,
        compass_files,
        max_chars=6000,
    )
    symbol_compass_block = f"{symbol_compass}\n\n" if symbol_compass else ""

    raw_targeted_cmd = (
        active_build_step.targeted_test_command.strip()
        if (active_build_step is not None and active_build_step.targeted_test_command.strip())
        else architect_output.targeted_test_command
    )
    safe_targeted_test = resolve_targeted_test_command(
        raw_targeted_cmd,
        handle.worktree_path,
    )
    targeted_test_line = (
        f"Targeted Fast Test Command (inner Build loop): `{safe_targeted_test}`\n"
        if safe_targeted_test
        else ""
    )
    if active_build_step is not None and not is_continuation:
        closing_instruction = (
            f"Implement ONLY active step `{active_build_step.step_id}` ({active_build_step.title}), "
            "leave the workspace compiling cleanly without breaking earlier completed steps, run "
            "verification commands until all checks pass locally, and output your Developer JSON."
        )
    elif is_continuation:
        closing_instruction = (
            "Inspect the existing worktree changes, make targeted fixes to address every item in "
            "the feedback above without rewriting already-working code from scratch, run verification "
            "commands until all checks pass locally, and output your Developer JSON."
        )
    else:
        closing_instruction = (
            "Implement the changes, resolve any merge conflicts completely, write tests, run "
            "verification commands until all checks pass locally, and output your Developer JSON."
        )
    plan_exclude = {"build_brief", "build_steps"} if active_build_step is not None else {"build_brief"}
    architect_plan_payload = architect_output.model_dump(exclude=plan_exclude)
    step_header_line = (
        f"Active Build Step: {build_step_index + 1}/{max(total_build_steps, build_step_index + 1)} "
        f"(`{active_build_step.step_id}`: {active_build_step.title})\n"
        if active_build_step is not None
        else ""
    )
    container_sandbox_block = (
        "## Container Sandbox Environment (Host-Owned Git)\n"
        "Your commands execute inside an isolated Docker/Podman container where **git is host-owned**. "
        "`/workspace/.git` points to a host path that is intentionally not mounted inside the container, "
        "so running `git` via `run_command` will fail with 'not a git repository' — this is expected "
        "and does NOT mean the workspace is broken. Do NOT run `git` commands inside `run_command`; "
        "simply edit files with your file tools and run build/lint/test commands. VibeFab handles all "
        "git diffing, staging, commits, and pushes automatically on the host.\n\n"
        if getattr(workspace, "is_containerized", False)
        else ""
    )

    feedback_stripped = rework_feedback.strip()
    is_verification_failure_feedback = (
        feedback_stripped.startswith("[Test Verification Gate Failed]")
        or feedback_stripped.startswith("[Build Local Verification Failed]")
        or feedback_stripped.startswith("[Build Step ")
        or feedback_stripped.startswith("[Regression Reverted]")
    )
    has_upstream_review_feedback = "## Previous Unresolved Feedback" in feedback_stripped
    has_merge_conflicts = bool(
        effective_conflict_info is not None and effective_conflict_info.has_conflicts
    )
    has_existing_edits_for_repair = bool(workspace.get_changed_files(handle))
    is_surgical_fix_mode = (
        is_continuation
        and is_verification_failure_feedback
        and not has_upstream_review_feedback
        and not has_merge_conflicts
        and has_existing_edits_for_repair
    )

    if is_surgical_fix_mode:
        # Laser-focused repair prompt: place the active failure at the very top and omit the
        # bulky greenfield Architect Plan / Build Brief / Symbol Compass / Parent Story dump so
        # local models stay locked onto fixing the specific failing check(s) instead of drifting.
        user_prompt = (
            f"# Issue #{issue.number}: {issue.title} (Targeted Verification Repair)\n"
            f"{step_header_line}"
            f"Rework Cycle: {rework_cycle} (Dev Fresh-Context Retry: {dev_retry_cycle})\n"
            f"Verification Commands: {json.dumps(target_config.commands.model_dump())}\n"
            + targeted_test_line
            + "\n"
            + "## Active Failure to Fix (Targeted Repair Mode — Read This First)\n"
            + "The implementation is ALREADY written in the worktree. Your ONLY job in this pass "
            + "is to fix the exact verification failure(s) below with minimal, surgical edits.\n"
            + "- Do NOT refactor already-working code, shared test fixtures, or passing tests unless "
            + "the failing assertion directly proves they are wrong.\n"
            + "- Open ONLY the failing file/line, apply the targeted fix, run the verification "
            + "command, and emit your Developer JSON as soon as checks pass.\n\n"
            + f"{feedback_stripped}\n\n"
            + container_sandbox_block
            + existing_worktree_block
            + multi_step_block
            + closing_instruction
        )
    else:
        standing_lessons_block = _resolve_standing_lessons_block(
            config,
            handle.worktree_path,
            standing_lessons=standing_lessons,
        )
        conflict_prompt_section = (
            f"## Active Merge Conflicts to Resolve\n{_format_conflict_block(effective_conflict_info)}\n\n"
            if has_merge_conflicts
            else ""
        )
        user_prompt = (
            f"# Issue #{issue.number}: {issue.title}\n"
            f"{step_header_line}"
            f"Rework Cycle: {rework_cycle} (Dev Fresh-Context Retry: {dev_retry_cycle})\n"
            f"Verification Commands: {json.dumps(target_config.commands.model_dump())}\n"
            + targeted_test_line
            + "\n"
            + container_sandbox_block
            + _format_repo_instructions(repo_instructions_source, repo_instructions)
            + standing_lessons_block
            + (f"{parent_story_context.strip()}\n\n" if parent_story_context.strip() else "")
            + existing_worktree_block
            + build_brief_block
            + multi_step_block
            + symbol_compass_block
            + "## Acceptance Criteria\n"
            + ("\n".join(f"- {c}" for c in ac_list) or "(see issue body)")
            + f"\n\n## Architect Plan\n{json.dumps(architect_plan_payload, indent=2)}\n\n"
            + conflict_prompt_section
            + f"## Prior Gate Feedback (Local Verification / QA / Specialist Reviewers / UAT)\n"
            f"{rework_feedback or '(first attempt)'}\n\n"
            + closing_instruction
        )
    dev_model_cfg = config.role_config(role)
    if (rework_cycle >= 1 or dev_retry_cycle >= 1) and dev_model_cfg.retry_reasoning_effort:
        dev_model_cfg = dev_model_cfg.model_copy(
            update={"reasoning_effort": dev_model_cfg.retry_reasoning_effort}
        )

    active_target_config = target_config
    latest_evidence: list[CommandEvidence] = []
    latest_failures: list[str] = []
    last_verified_mutation: int | None = None
    last_verified_passed = False
    verify_attempts = 0
    last_failure_fingerprint = ""
    same_failure_streak = 0
    failure_fingerprint_counts: dict[str, int] = {}
    max_same_local = config.guardrails.max_consecutive_same_local_failures

    def _run_local_verification() -> tuple[bool, str]:
        nonlocal active_target_config, latest_evidence, latest_failures
        nonlocal last_verified_mutation, last_verified_passed

        budget.check()
        if (
            active_target_config.stack == "generic"
            and config.target_repo_config_override is None
        ):
            refreshed = TargetRepoConfig.load_or_detect(handle.worktree_path)
            if refreshed.stack != "generic":
                active_target_config = refreshed

        evidence, failures, _unresolved, passed = _run_deterministic_checks(
            workspace=workspace,
            handle=handle,
            target_config=active_target_config,
            timeout=timeout,
            role=role,
            event_prefix="dev_command",
            guardrails=config.guardrails,
            on_event=on_event,
            targeted_test_command=safe_targeted_test,
        )
        latest_evidence = evidence
        latest_failures = failures
        last_verified_mutation = toolbox.mutation_count
        last_verified_passed = passed
        if passed:
            return True, ""
        failure_msg = format_verification_failures(
            header="Developer Local Verification Failed",
            summary=(
                "Your local verification checks failed. Fix every failure below using your "
                "tools and verify they pass before finishing — do not hand broken code to QA."
            ),
            failures=failures,
            evidence=evidence,
        )
        return False, failure_msg

    manifest_only_nudges = 0
    no_edit_rework_nudges = 0
    is_rework_pass = (rework_cycle > 0) or handle.is_rework
    before_rework_diff = (
        workspace.get_diff(handle, against_base=True) if is_rework_pass else ""
    )
    before_step_diff = (
        workspace.get_diff(handle, against_base=True)
        if active_build_step is not None and not is_rework_pass
        else ""
    )

    def _head_is_wip_sync_or_pause_checkpoint() -> bool:
        recent_head = workspace.get_recent_commits(handle, limit=1).strip()
        head_subject = recent_head.split(" ", 1)[1].strip() if " " in recent_head else recent_head
        return head_subject.startswith(("wip(pause):", "wip(merge-sync):"))

    def _rework_has_zero_file_changes() -> bool:
        if not is_rework_pass:
            return False
        if toolbox.file_mutation_count > 0 or _head_is_wip_sync_or_pause_checkpoint():
            return False
        return workspace.get_diff(handle, against_base=True) == before_rework_diff

    def _active_build_step_has_zero_file_changes() -> bool:
        if active_build_step is None or is_rework_pass:
            return False
        if toolbox.file_mutation_count > 0 or _head_is_wip_sync_or_pause_checkpoint():
            return False
        if dev_retry_cycle == 0:
            return workspace.get_diff(handle, against_base=True) == before_step_diff
        # On a fresh-context retry of a build step, allow verification if an earlier attempt
        # of this same step already left edits (uncommitted or committed as `wip(retry):`).
        if workspace.get_diff(handle, against_base=False).strip():
            return False
        recent_head = workspace.get_recent_commits(handle, limit=1).strip()
        head_subject = recent_head.split(" ", 1)[1].strip() if " " in recent_head else recent_head
        return not head_subject.startswith(("wip(retry):", "wip(pause):", "wip(merge-sync):"))

    def _initial_build_has_zero_file_changes() -> bool:
        if is_rework_pass or active_build_step is not None:
            return False
        if toolbox.file_mutation_count > 0:
            return False
        return len(workspace.get_changed_files(handle)) == 0

    _manifest_only_basenames = {
        "Cargo.toml",
        "Cargo.lock",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "pyproject.toml",
        "uv.lock",
        "poetry.lock",
        "go.mod",
        "go.sum",
    }

    def _completion_gate() -> str | None:
        nonlocal verify_attempts, last_failure_fingerprint, same_failure_streak
        nonlocal manifest_only_nudges, no_edit_rework_nudges
        budget.check()
        # Guard against rework, active multi-step, OR initial Build passes that try to finish
        # without modifying any files (e.g., after exhausting reads — earlier checkpointed steps
        # must NOT allow a subsequent step with 0 edits to exit green).
        if (
            _rework_has_zero_file_changes()
            or _active_build_step_has_zero_file_changes()
            or _initial_build_has_zero_file_changes()
        ) and no_edit_rework_nudges < 1:
            no_edit_rework_nudges += 1
            if active_build_step is not None and not is_rework_pass:
                return (
                    "[No Changes Applied] You have not modified or created any files for active "
                    f"step `{active_build_step.step_id}` ({active_build_step.title}) yet (earlier "
                    "checkpointed steps do not satisfy this step). Apply this step's planned "
                    "implementation using `edit_file` or `write_file` and verify it compiles and "
                    "passes tests before finishing."
                )
            return (
                "[No Changes Applied] You have not modified or created any files yet. "
                "Apply the planned implementation using `edit_file` or `write_file` and verify "
                "it compiles and passes tests before finishing."
            )
        # Guard against initial Build runs that only edited dependency manifests/lockfiles
        # (e.g., adding crates to Cargo.toml) without writing any implementation or tests.
        if not handle.is_rework and manifest_only_nudges < 1:
            changed = workspace.get_changed_files(handle)
            if changed and all(Path(p).name in _manifest_only_basenames for p in changed):
                manifest_only_nudges += 1
                return (
                    "[Implementation Incomplete] You only modified dependency manifest/lock "
                    f"files ({', '.join(changed)}) without writing any source code or tests yet. "
                    "Implement the required functionality and tests before finishing. Tip: you "
                    "can use `list_files`, `search_code`, and `read_file` on local read-only "
                    "dependency caches (e.g., `~/.cargo/registry/src` after `cargo fetch`) to "
                    "inspect third-party crate APIs directly."
                )
        # If no edits/commands ran since the previous check, don't spin re-running identical failures.
        if last_verified_mutation is not None and last_verified_mutation == toolbox.mutation_count:
            return None
        passed, failure_msg = _run_local_verification()
        if passed:
            same_failure_streak = 0
            last_failure_fingerprint = ""
            return None

        verify_attempts += 1
        fp = compute_failure_fingerprint(
            "developer_verification",
            latest_failures,
            failure_msg,
            worktree_root=handle.worktree_path,
        )
        if fp == last_failure_fingerprint:
            same_failure_streak += 1
        else:
            same_failure_streak = 1
            last_failure_fingerprint = fp
        failure_fingerprint_counts[fp] = failure_fingerprint_counts.get(fp, 0) + 1

        stagnant_local = max_same_local > 0 and (
            same_failure_streak >= max_same_local
            or failure_fingerprint_counts[fp] >= max_same_local + 1
        )
        _emit_progress(
            on_event,
            "dev_verification_failed",
            role=role.value,
            attempt=verify_attempts,
            same_failure_streak=same_failure_streak,
            max_same_failure_streak=max_same_local,
            stagnant=stagnant_local,
            failures=list(latest_failures),
        )
        # If stuck repeating the exact same local failure, exit cleanly so Option A
        # resets into a fresh-context Developer retry instead of thrashing in-place.
        if stagnant_local:
            return None
        return failure_msg

    output, transcript, usage = run_structured_role_loop(
        gateway=gateway,
        role=role,
        model_config=dev_model_cfg,
        system_prompt=compose_phase_system_prompt(role, phase_skill),
        user_prompt=user_prompt,
        budget=budget,
        schema_cls=DeveloperOutput,
        toolbox=toolbox,
        on_event=on_event,
        completion_gate=_completion_gate,
    )

    # Never pass a rework, active multi-step, OR initial Build through if it made zero file edits.
    if _rework_has_zero_file_changes():
        last_verified_passed = False
        latest_failures = [
            "Rework Build pass made zero file modifications; skipping Test/Review on unchanged code."
        ]
    elif _active_build_step_has_zero_file_changes():
        assert active_build_step is not None
        last_verified_passed = False
        latest_failures = [
            f"Build step '{active_build_step.step_id}' ({active_build_step.title}) made zero file "
            "modifications; retrying this step in a fresh context instead of checkpointing 0 edits."
        ]
    elif _initial_build_has_zero_file_changes():
        last_verified_passed = False
        latest_failures = [
            "Initial Build pass made zero file modifications (worktree unchanged vs. base branch); "
            "retrying in a fresh context with prior reconnaissance notes instead of sending 0 edits to Test/Review."
        ]
    elif last_verified_mutation is None or last_verified_mutation != toolbox.mutation_count:
        # Always verify the final workspace state deterministically so local_checks_passed is ground truth.
        _run_local_verification()

    output.local_checks_passed = last_verified_passed
    output.command_evidence = latest_evidence
    output.failures = latest_failures
    return output, transcript, usage


def run_qa_tester(
    gateway: LLMGateway,
    config: FactoryConfig,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    target_config: TargetRepoConfig,
    issue: GitHubIssue,
    po_output: ProductOwnerOutput | None,
    budget: CostBudgetTracker,
    on_event: ProgressCallback | None = None,
    sandbox_config: ResolvedSandboxConfig | None = None,
    architect_output: ArchitectOutput | None = None,
    audit: AuditStore | None = None,
    run_id: str | None = None,
    phase_skill: ResolvedPhaseSkill | None = None,
) -> tuple[QATestOutput, list[dict[str, Any]], TokenUsage]:
    """Pre-review verification gate: runs deterministic checks + optional headless UI verification first."""
    role = RoleName.QA_TESTER
    timeout = min(
        config.guardrails.command_timeout_seconds,
        target_config.timeouts.command_seconds,
    )

    # 1. Deterministically run configured / auto-detected verification commands BEFORE any LLM call.
    deterministic_evidence, failures, _unresolved, passed = _run_deterministic_checks(
        workspace=workspace,
        handle=handle,
        target_config=target_config,
        timeout=timeout,
        role=role,
        event_prefix="qa_command",
        guardrails=config.guardrails,
        on_event=on_event,
        sandbox_config=sandbox_config,
    )

    # Short-circuit: never spend LLM reviewer or QA-agent turns on a failing build/test/conflict state!
    if not passed:
        output = QATestOutput(
            decision="fail",
            summary="Deterministic pre-review verification gate failed; returning to Developer.",
            command_evidence=deterministic_evidence,
            failures=failures,
            notes="Short-circuited before LLM review to save inference budget.",
        )
        return output, [], TokenUsage()

    # 1b. Deterministic diff integrity guards: conformance anti-carve-out & production stub detection.
    diff_text = workspace.get_diff(handle, against_base=True)
    integrity_report = run_diff_integrity_guards(
        diff_text,
        conformance_suites=target_config.conformance_suites,
        ban_production_stubs=target_config.ban_production_stubs,
        worktree_path=handle.worktree_path,
    )
    _emit_progress(
        on_event,
        "integrity_guard_completed",
        role=role.value,
        passed=integrity_report.passed,
        summary=integrity_report.summary,
        checked_files=integrity_report.checked_files,
        conformance_files_checked=integrity_report.conformance_files_checked,
        violations=[v.model_dump() for v in integrity_report.violations],
    )
    if not integrity_report.passed:
        integrity_failures = format_integrity_violations(integrity_report)
        output = QATestOutput(
            decision="fail",
            summary=integrity_report.summary,
            command_evidence=deterministic_evidence,
            integrity_report=integrity_report,
            failures=integrity_failures,
            notes=(
                "Short-circuited before LLM QA/review due to deterministic conformance carve-out "
                "or production stub violations. Fix every violation in place without weakening "
                "conformance suites or leaving stubbed backend methods."
            ),
        )
        return output, [], TokenUsage()

    # 2. Optional headless UI verification (Playwright web or Xvfb desktop) when enabled.
    resolved_sandbox = sandbox_config or resolve_sandbox_config(
        config.sandbox,
        target_config.sandbox,
        stack=target_config.stack,
    )
    ui_report: UIVerificationReport | None = None
    if resolved_sandbox.ui_verification.enabled:
        changed_files = workspace.get_changed_files(handle)
        risk_surfaces = list(architect_output.risk_surfaces) if architect_output is not None else []
        _emit_progress(
            on_event,
            "ui_verification_started",
            role=role.value,
            mode=resolved_sandbox.ui_verification.mode,
            backend=resolved_sandbox.backend,
        )
        ui_report = run_ui_verification(
            workspace=workspace,
            handle=handle,
            sandbox_config=resolved_sandbox,
            changed_files=changed_files,
            risk_surfaces=risk_surfaces,
            timeout_seconds=timeout,
            audit=audit,
            run_id=run_id,
        )
        if ui_report is not None:
            hygiene_cfg = resolve_verification_hygiene(config.guardrails, target_config)
            for ui_ev in ui_report.command_evidence:
                apply_verification_hygiene(ui_ev, hygiene_cfg)
            _emit_progress(
                on_event,
                "ui_verification_completed",
                role=role.value,
                mode=ui_report.mode,
                backend=ui_report.backend,
                executed=ui_report.executed,
                passed=ui_report.passed,
                summary=ui_report.summary,
                screenshots_count=len(ui_report.screenshots),
            )
            if ui_report.executed and not ui_report.passed:
                ui_failures = list(ui_report.failures) or [ui_report.summary]
                combined_evidence = deterministic_evidence + list(ui_report.command_evidence)
                output = QATestOutput(
                    decision="fail",
                    summary=f"Headless UI verification failed: {ui_report.summary}",
                    command_evidence=combined_evidence,
                    ui_verification=ui_report,
                    integrity_report=integrity_report,
                    failures=ui_failures,
                    notes="Short-circuited before LLM review due to headless UI verification failure.",
                )
                return output, [], TokenUsage()

    combined_for_hygiene = deterministic_evidence + (
        list(ui_report.command_evidence) if ui_report is not None else []
    )
    hygiene_block = format_hygiene_warnings_block(combined_for_hygiene)

    # Short-circuit redundant QA LLM pass when deterministic verification commands and diff
    # integrity guards all passed cleanly with zero hygiene warnings; Review and Accept still
    # inspect code quality, security, and Acceptance Criteria immediately downstream.
    if (
        config.guardrails.skip_qa_llm_when_deterministic_passes
        and deterministic_evidence
        and not hygiene_block
    ):
        output = QATestOutput(
            decision="pass",
            summary=(
                f"All {len(combined_for_hygiene)} deterministic verification check(s) and diff "
                "integrity guards passed with zero hygiene warnings."
            ),
            command_evidence=combined_for_hygiene,
            ui_verification=ui_report,
            integrity_report=integrity_report,
            failures=[],
            notes=(
                "Short-circuited redundant QA LLM turn after clean deterministic verification; "
                "Review and Accept verify coverage and Acceptance Criteria downstream."
            ),
        )
        return output, [], TokenUsage()

    evidence_summary = (
        "\n\n".join(
            f"### `{ev.name}` (`{ev.command}`) -> exit_code={ev.exit_code} ({ev.duration_seconds}s)\n"
            f"STDOUT:\n{ev.stdout[:2500]}\nSTDERR:\n{ev.stderr[:2500]}"
            for ev in deterministic_evidence
        )
        or "(no automated commands configured or auto-detected)"
    )
    ui_summary_block = format_ui_verification_summary(ui_report)
    integrity_summary_block = format_integrity_report_markdown(integrity_report)

    toolbox = WorkspaceToolbox(
        workspace=workspace,
        handle=handle,
        allowed_tools=WRITE_EXEC_TOOLS,
        command_timeout_seconds=timeout,
    )
    ac_list = po_output.acceptance_criteria if po_output is not None else []
    user_prompt = (
        f"# Pre-Review QA Gate for Issue #{issue.number}: {issue.title}\n\n"
        f"## Acceptance Criteria\n"
        + ("\n".join(f"- {c}" for c in ac_list) or "(see issue body)")
        + f"\n\n## Deterministic Verification Results (ALL PASSED)\n{evidence_summary}\n\n"
        + f"## Diff Integrity Guard\n{integrity_summary_block}\n\n"
        + (
            f"## Verification Hygiene Alerts\n{hygiene_block}\n\n"
            if hygiene_block
            else ""
        )
        + (
            f"## Headless UI Verification Results\n{ui_summary_block}\n\n"
            if ui_summary_block
            else ""
        )
        + "Verify coverage against the Acceptance Criteria, inspect any Verification Hygiene Alerts "
        "(silent skips or slow/DoS tests), run any extra edge-case checks if needed, "
        "and output your QATestOutput JSON."
    )
    output, transcript, usage = run_structured_role_loop(
        gateway=gateway,
        role=role,
        model_config=config.role_config(role),
        system_prompt=compose_phase_system_prompt(role, phase_skill),
        user_prompt=user_prompt,
        budget=budget,
        schema_cls=QATestOutput,
        toolbox=toolbox,
        on_event=on_event,
    )
    output.command_evidence = combined_for_hygiene
    output.ui_verification = ui_report
    output.integrity_report = integrity_report
    return output, transcript, usage


_LOCKFILE_BASENAMES: frozenset[str] = frozenset(
    {
        "Cargo.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
        "poetry.lock",
        "go.sum",
    }
)


def _split_diff_by_file(diff_text: str) -> list[tuple[str, str]]:
    """Split a unified git diff into `(rel_path, section_text)` pairs."""
    if not diff_text.strip():
        return []
    sections: list[tuple[str, str]] = []
    cur_path = ""
    cur_lines: list[str] = []
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if cur_lines:
                sections.append((cur_path, "".join(cur_lines)))
            cur_lines = [line]
            parts = line.strip().split()
            if len(parts) >= 4 and parts[3].startswith("b/"):
                cur_path = parts[3][2:]
            elif len(parts) >= 3 and parts[2].startswith("a/"):
                cur_path = parts[2][2:]
            else:
                cur_path = ""
        else:
            cur_lines.append(line)
    if cur_lines:
        sections.append((cur_path, "".join(cur_lines)))
    return sections


def _format_review_diff_block(
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    *,
    planned_files: list[str] | None = None,
    max_chars: int = 24000,
) -> tuple[str, str]:
    """Return `(changed_files_markdown, git_diff_markdown)` with explicit truncation metadata.

    Prioritizes planned target files ahead of auxiliary/lockfiles so large greenfield PRs never
    hide rework targets behind `.gitignore` or `Cargo.lock`, and appends an explicit notice so
    reviewers never false-reject a PR simply because the inline diff preview was capped.
    """
    changed_files = workspace.get_changed_files(handle)
    planned_set = {p.lstrip("./") for p in (planned_files or []) if p}
    if changed_files:
        file_lines = [
            f"- `{path}`{' (planned target)' if path.lstrip('./') in planned_set else ''}"
            for path in changed_files
        ]
        changed_files_block = (
            f"## Changed Files ({len(changed_files)} total in worktree)\n"
            + "\n".join(file_lines)
        )
    else:
        changed_files_block = "## Changed Files\n(none)"

    full_diff = workspace.get_diff(handle, against_base=True)
    if not full_diff:
        return changed_files_block, "## Git Diff\n```diff\n(empty diff)\n```"

    if len(full_diff) <= max_chars:
        return changed_files_block, f"## Git Diff\n```diff\n{full_diff}\n```"

    # Prioritize planned target files first, then other non-lockfile source files, then lockfiles.
    sections = _split_diff_by_file(full_diff)
    if sections:
        def _priority(item: tuple[str, str]) -> tuple[int, str]:
            path = item[0].lstrip("./")
            is_lock = Path(path).name in _LOCKFILE_BASENAMES
            if path in planned_set:
                return (0, path)
            if not is_lock:
                return (1, path)
            return (2, path)

        ordered = sorted(sections, key=_priority)
        preview_parts: list[str] = []
        omitted_files: list[str] = []
        used_chars = 0
        for path, body in ordered:
            remaining = max_chars - used_chars
            if remaining <= 200:
                if path:
                    omitted_files.append(path)
                continue
            if len(body) <= remaining:
                preview_parts.append(body)
                used_chars += len(body)
            else:
                preview_parts.append(body[:remaining])
                used_chars += remaining
                if path:
                    omitted_files.append(f"{path} (partial)")
        preview_text = "".join(preview_parts)
    else:
        preview_text = full_diff[:max_chars]
        omitted_files = []

    omitted_note = (
        f"Files partially shown or omitted from inline preview: {', '.join(f'`{p}`' for p in omitted_files[:15])}"
        + (f" (+{len(omitted_files) - 15} more)" if len(omitted_files) > 15 else "")
        + ".\n"
        if omitted_files
        else ""
    )
    truncation_banner = (
        f"\n[INLINE DIFF PREVIEW TRUNCATED: showing {len(preview_text):,} of {len(full_diff):,} "
        f"total diff chars across {len(changed_files)} changed file(s).\n"
        f"{omitted_note}"
        "IMPORTANT: Every file listed under 'Changed Files' above exists in the worktree. "
        "Use `read_file` or `search_code` to inspect any file beyond this preview. "
        "NEVER reject a PR or claim a file is 'missing' or 'truncated' solely because this inline "
        "preview was capped.]"
    )
    return (
        changed_files_block,
        f"## Git Diff (prioritized preview)\n```diff\n{preview_text}\n```{truncation_banner}",
    )


def _format_sandbox_environment_block(
    handle: WorkspaceHandle,
    target_config: TargetRepoConfig | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Summarize active sandbox backend, sidecar services, and injected env var NAMES (never values).

    Gives Review and Accept ground-truth visibility that e.g. `postgres` + `DATABASE_URL` were
    live inside the sandbox container when deterministic `Test` commands ran.
    """
    services = list(handle.sandbox_services or [])
    configured_services = (
        dict(target_config.sandbox.services or {})
        if target_config is not None and target_config.sandbox is not None
        else {}
    )
    if not services and configured_services and handle.sandbox_backend in {"docker", "podman"}:
        services = list(configured_services.keys())
    if not services and not handle.sandbox_backend:
        return None, ""

    service_entries: list[dict[str, Any]] = []
    injected_env_names: list[str] = []
    for svc_name in services:
        svc_cfg = configured_services.get(svc_name)
        env_keys = sorted(str(k) for k in (svc_cfg.expose_env.keys() if svc_cfg else ()))
        for k in env_keys:
            if k not in injected_env_names:
                injected_env_names.append(k)
        entry: dict[str, Any] = {"name": svc_name}
        if svc_cfg is not None and svc_cfg.image:
            entry["image"] = svc_cfg.image
        if env_keys:
            entry["injected_env_vars"] = env_keys
        service_entries.append(entry)

    payload: dict[str, Any] = {
        "backend": handle.sandbox_backend or "host",
        "active_services": service_entries,
        "injected_env_vars": injected_env_names,
    }
    if not services:
        return payload, ""

    lines = [
        f"Sandbox Backend: `{handle.sandbox_backend or 'container'}`",
        "Active Sidecar Services (running and health-checked before Build/Test commands executed):",
    ]
    for entry in service_entries:
        img = f" (`{entry['image']}`)" if entry.get("image") else ""
        envs = (
            " — injected env vars: " + ", ".join(f"`{k}`" for k in entry["injected_env_vars"])
            if entry.get("injected_env_vars")
            else ""
        )
        lines.append(f"- `{entry['name']}`{img}{envs}")
    lines.append(
        "All deterministic Test commands above executed inside this sandbox container with these "
        "sidecar services reachable and these environment variables automatically injected."
    )
    return payload, "\n".join(lines)


def _compact_command_output_summary(stdout: str, max_chars: int = 1200) -> str:
    """Extract a compact test-runner summary from command stdout for Accept evidence."""
    text = (stdout or "").strip()
    if not text:
        return ""
    summary_lines = [
        line.strip()
        for line in text.splitlines()
        if any(
            marker in line.lower()
            for marker in (
                "running ",
                "test result:",
                "passed",
                "failed",
                "ok.",
                "error",
                "conformance",
                "audit-unsafe",
            )
        )
    ]
    if summary_lines:
        joined = "\n".join(summary_lines)
        if len(joined) > max_chars:
            return "...\n" + joined[-max_chars:]
        return joined
    if len(text) > max_chars:
        return "...\n" + text[-max_chars:]
    return text


def run_specialist_reviewer(
    role: RoleName,
    gateway: LLMGateway,
    config: FactoryConfig,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    issue: GitHubIssue,
    po_output: ProductOwnerOutput | None,
    architect_output: ArchitectOutput,
    budget: CostBudgetTracker,
    protected_paths_hit: list[str] | None = None,
    trigger_reason: str = "",
    ui_verification: UIVerificationReport | None = None,
    qa_command_evidence: list[CommandEvidence] | None = None,
    on_event: ProgressCallback | None = None,
    phase_skill: ResolvedPhaseSkill | None = None,
    rework_cycle: int = 0,
    previous_review: CodeReviewOutput | None = None,
    existing_pr: PullRequestInfo | None = None,
    target_config: TargetRepoConfig | None = None,
    standing_lessons: str | None = None,
) -> tuple[CodeReviewOutput, list[dict[str, Any]], TokenUsage]:
    """Run a specialist reviewer (code_reviewer, security_reviewer, or ux_ui_reviewer).

    On Cycle 0, performs a full cold audit of the change set. On rework cycles (`rework_cycle >= 1`),
    receives its own previous findings so it verifies resolution and checks for regressions instead
    of moving the goalposts across untouched code.
    """
    toolbox = WorkspaceToolbox(
        workspace=workspace,
        handle=handle,
        allowed_tools=READ_ONLY_TOOLS,
        command_timeout_seconds=config.guardrails.command_timeout_seconds,
    )
    prior_finding_files = [
        f.file
        for f in (previous_review.findings if previous_review is not None else [])
        if f.file
    ]
    prioritized_files = list(dict.fromkeys([*prior_finding_files, *architect_output.files_to_modify]))
    changed_files_block, diff_block = _format_review_diff_block(
        workspace,
        handle,
        planned_files=prioritized_files,
    )
    unresolved = workspace.find_unresolved_conflicts(handle)
    ac_list = po_output.acceptance_criteria if po_output is not None else []
    protected_list = protected_paths_hit or []
    ui_summary_block = (
        format_ui_verification_summary(ui_verification)
        if ui_verification is not None and role == RoleName.UX_UI_REVIEW
        else ""
    )
    hygiene_block = (
        format_hygiene_warnings_block(qa_command_evidence)
        if qa_command_evidence and role in {RoleName.SECURITY_REVIEW, RoleName.CODE_REVIEW}
        else ""
    )
    standing_lessons_block = (
        _resolve_standing_lessons_block(
            config,
            handle.worktree_path,
            standing_lessons=standing_lessons,
        )
        if role == RoleName.SECURITY_REVIEW
        else ""
    )
    prior_review_block = ""
    if rework_cycle >= 1 and previous_review is not None:
        prior_lines = [
            f"- [{f.severity}] `{f.file}:{f.line or ''}` — {f.message}"
            + (f" (Suggested fix: {f.suggestion})" if f.suggestion else "")
            for f in previous_review.findings
        ]
        findings_section = (
            "\n".join(prior_lines) if prior_lines else "(no specific findings listed)"
        )
        prior_review_block = (
            f"## Previous Review Findings (Rework Verification — Cycle {rework_cycle})\n"
            f"Prior Verdict: `{previous_review.decision}` — {previous_review.summary}\n"
            f"{findings_section}\n\n"
            "**REWORK CONVERGENCE RULE:** This is Rework Review Cycle "
            f"{rework_cycle}. Your primary job is to verify that every prior `critical`/`major` "
            "finding above has been fixed cleanly and that the rework edits did not introduce "
            "regressions. Do NOT move the goalposts by inventing new stylistic nitpicks or "
            "re-litigating untouched code that already passed earlier review unless you uncover "
            "an unmistakable security vulnerability or correctness regression. If all prior "
            "critical/major findings are resolved and no new critical/major regression was "
            "introduced, output `decision: \"approve\"`.\n\n"
        )
    external_feedback_block = ""
    if handle.is_rework and (existing_pr is not None or issue.comments):
        ext_fb = _format_external_feedback(issue, existing_pr)
        if ext_fb and ext_fb != "(none)":
            external_feedback_block = (
                f"## Out-of-Band Rework Feedback (PR / Issue Comments)\n{ext_fb}\n\n"
            )
    allowed_write_paths = list(
        dict.fromkeys(
            p.strip()
            for p in [
                *architect_output.files_to_modify,
                *(f for bs in (architect_output.build_steps or []) for f in bs.files_to_modify),
            ]
            if str(p).strip()
        )
    )
    write_scope_block = ""
    if allowed_write_paths:
        scope_preview = "\n".join(f"- `{p}`" for p in allowed_write_paths[:40])
        if len(allowed_write_paths) > 40:
            scope_preview += f"\n- ... (+{len(allowed_write_paths) - 40} more)"
        write_scope_block = (
            "## Build Write-Scope Boundary (Hard Guardrail)\n"
            "The Build phase is strictly sandboxed to edit ONLY the planned files listed below:\n"
            f"{scope_preview}\n\n"
            "**SCOPE RULE:** Do NOT reject or demand edits to files outside this allowed write scope "
            "(Build's safety sandbox blocks writes outside these paths with `SAFETY_ERROR`). "
            "If a bug can be fixed inside the allowed files, suggest that concrete in-scope fix; "
            "only mention out-of-scope follow-ups as non-blocking minor observations.\n\n"
        )
    review_instruction = (
        "Verify that the prior findings above are resolved cleanly without regressions (using "
        "`read_file`/`search_code` for any files beyond the inline diff preview) and output your "
        "CodeReviewOutput JSON."
        if prior_review_block
        else (
            "Review the full change set cold (using `read_file`/`search_code` for any files beyond "
            "the inline diff preview) and output your CodeReviewOutput JSON."
        )
    )
    _, sandbox_env_block = _format_sandbox_environment_block(handle, target_config)
    user_prompt = (
        f"# Independent Specialist Review ({role.value}) for Issue #{issue.number}: {issue.title}\n"
        + (f"Trigger Reason: {trigger_reason}\n" if trigger_reason else "")
        + (f"Protected Paths Modified: {protected_list}\n" if protected_list else "")
        + "\n## Acceptance Criteria\n"
        + ("\n".join(f"- {c}" for c in ac_list) or "(see issue body)")
        + f"\n\n## Architect Plan\n{json.dumps(architect_output.model_dump(), indent=2)}\n\n"
        + write_scope_block
        + standing_lessons_block
        + (
            f"## Active Sandbox Services & Injected Environment\n{sandbox_env_block}\n\n"
            if sandbox_env_block
            else ""
        )
        + prior_review_block
        + external_feedback_block
        + f"## Unresolved Merge Conflict Files Detected\n{unresolved or 'None'}\n\n"
        + (
            f"## Verification Hygiene Alerts\n{hygiene_block}\n\n"
            if hygiene_block
            else ""
        )
        + (
            f"## Headless UI Verification Runtime Evidence\n{ui_summary_block}\n\n"
            if ui_summary_block
            else ""
        )
        + f"{changed_files_block}\n\n{diff_block}\n\n"
        + review_instruction
    )
    output, transcript, usage = run_structured_role_loop(
        gateway=gateway,
        role=role,
        model_config=config.role_config(role),
        system_prompt=compose_phase_system_prompt(role, phase_skill),
        user_prompt=user_prompt,
        budget=budget,
        schema_cls=CodeReviewOutput,
        toolbox=toolbox,
        on_event=on_event,
    )
    if unresolved and output.decision == "approve":
        output.decision = "reject"
        output.summary = (
            f"Unresolved merge conflict markers remain in: {', '.join(unresolved)}. "
            + output.summary
        )
    return output, transcript, usage


def adversarial_security_json_schema() -> dict[str, Any]:
    """Strict JSON Schema for Frontier Adversarial Security Review verdicts."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["decision", "summary", "findings"],
        "properties": {
            "decision": {
                "type": "string",
                "enum": ["approve", "request_changes"],
            },
            "summary": {"type": "string"},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["severity", "file", "line", "message", "suggestion"],
                    "properties": {
                        "severity": {
                            "type": "string",
                            "enum": ["critical", "major", "minor"],
                        },
                        "file": {"type": "string"},
                        "line": {"type": ["integer", "null"]},
                        "message": {"type": "string"},
                        "suggestion": {"type": "string"},
                    },
                },
            },
        },
    }


def build_adversarial_security_prompt(
    *,
    repo_name: str,
    issue: GitHubIssue,
    po_output: ProductOwnerOutput | None,
    architect_output: ArchitectOutput,
    routing: ReviewRoutingPlan,
    diff_text: str,
    repo_instructions_source: str = "",
    repo_instructions: str = "",
    phase_skill: ResolvedPhaseSkill | None = None,
    max_diff_chars: int = 24_000,
) -> str:
    """Build the read-only Frontier Adversarial Security Review prompt with mandatory checklist."""
    ac_list = po_output.acceptance_criteria if po_output is not None else []
    diff_snippet = diff_text
    if len(diff_snippet) > max_diff_chars:
        diff_snippet = (
            diff_snippet[:max_diff_chars]
            + f"\n... [diff truncated at {max_diff_chars} chars; inspect full files read-only in the worktree]"
        )

    sections: list[str] = [
        f"# Frontier Adversarial Security Review — `{repo_name}` Issue #{issue.number}: {issue.title}",
        "You are an independent **Adversarial Security & Cryptography Auditor** operating in a "
        "**read-only** worktree before Accept/Publish. Do NOT modify files, run `git commit`, or "
        "run `git push`. Inspect the diff and surrounding files read-only to find subtle security, "
        "cryptographic, protocol, DoS, and concurrency defects that routine reviews miss.",
        "## Trigger Context\n"
        + f"- **Reasons:** {'; '.join(routing.adversarial_security_reasons) or 'high-risk security review'}\n"
        + f"- **High-Risk Paths Touched:** {routing.adversarial_security_paths_hit or '(flagged via Plan risk_surfaces)'}\n"
        + f"- **Plan Risk Surfaces:** {architect_output.risk_surfaces or []}",
        ADVERSARIAL_SECURITY_CHECKLIST.strip(),
    ]
    if repo_instructions.strip():
        sections.append(
            _format_repo_instructions(repo_instructions_source or "AGENTS.md", repo_instructions).strip()
        )
    if phase_skill is not None and phase_skill.instructions.strip():
        sections.append(
            f"## Repository Security Review Skill (`{phase_skill.name}`)\n{phase_skill.instructions.strip()}"
        )
    sections.append(
        "## Acceptance Criteria\n"
        + ("\n".join(f"- {c}" for c in ac_list) or "(see issue body)")
        + f"\n\n## Issue Body\n{issue.body or '(empty)'}"
    )
    sections.append(
        f"## Git Diff (`origin/{issue.number}` working diff)\n"
        f"```diff\n{diff_snippet or '(empty diff)'}\n```"
    )
    schema_json = json.dumps(adversarial_security_json_schema(), indent=2)
    sections.append(
        "## Required Structured Output\n"
        "Respond ONLY with a single JSON object conforming to this schema:\n"
        f"```json\n{schema_json}\n```\n"
        "Rules:\n"
        "- Return `\"decision\": \"request_changes\"` if ANY concrete critical or major security, "
        "cryptographic, DoS, concurrency, or secret-hygiene vulnerability exists.\n"
        "- Return `\"decision\": \"approve\"` ONLY when every checklist item holds or is cleanly mitigated.\n"
        "- Every finding MUST include concrete `file`, `line` (or `null`), `severity`, `message`, and `suggestion`."
    )
    return "\n\n---\n\n".join(sections)


def _parse_adversarial_security_payload(
    payload: dict[str, Any],
) -> tuple[CodeReviewOutput, str]:
    """Normalize a Frontier adversarial security verdict into `(CodeReviewOutput, audit_decision)`."""
    raw_decision = str(payload.get("decision") or "").strip().lower()
    summary = str(payload.get("summary") or "").strip()
    raw_findings = payload.get("findings")
    findings: list[CodeReviewFinding] = []
    if isinstance(raw_findings, list):
        for item in raw_findings:
            if not isinstance(item, dict):
                continue
            sev_raw = str(item.get("severity") or "major").strip().lower()
            sev: str = sev_raw if sev_raw in {"critical", "major", "minor"} else "major"
            raw_line = item.get("line")
            line_val = int(raw_line) if isinstance(raw_line, int) else None
            findings.append(
                CodeReviewFinding(
                    severity=sev,  # type: ignore[arg-type]
                    file=str(item.get("file") or "").strip(),
                    line=line_val,
                    message=str(item.get("message") or "").strip(),
                    suggestion=str(item.get("suggestion") or "").strip(),
                )
            )

    has_blocking_finding = any(f.severity in {"critical", "major"} for f in findings)
    if raw_decision in {"request_changes", "reject", "fail"} or has_blocking_finding:
        review_decision = "reject"
        audit_decision = "request_changes"
    elif raw_decision == "approve":
        review_decision = "approve"
        audit_decision = "approve"
    else:
        # Fail closed on unrecognized decision values.
        review_decision = "reject"
        audit_decision = "request_changes"
        if not summary:
            summary = f"Unrecognized adversarial security decision '{raw_decision}'; failing closed."

    return (
        CodeReviewOutput(
            decision=review_decision,  # type: ignore[arg-type]
            summary=summary or ("Adversarial security review approved." if review_decision == "approve" else "Adversarial security review requested changes."),
            findings=findings,
        ),
        audit_decision,
    )


def run_adversarial_security_review(
    *,
    config: FactoryConfig,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    issue: GitHubIssue,
    po_output: ProductOwnerOutput | None,
    architect_output: ArchitectOutput,
    routing: ReviewRoutingPlan,
    repo_instructions_source: str = "",
    repo_instructions: str = "",
    phase_skill: ResolvedPhaseSkill | None = None,
    frontier_registry: FrontierProviderRegistry | None = None,
    provider_override: FrontierProvider | None = None,
    on_event: ProgressCallback | None = None,
) -> tuple[CodeReviewOutput, list[dict[str, Any]], TokenUsage, str, str]:
    """Execute a read-only Frontier Adversarial Security Review and return structured output.

    Returns `(review_output, transcript, usage, model_label, audit_decision)`.
    """
    adv_cfg = config.adversarial_security
    diff_text = workspace.get_diff(handle, against_base=True)
    prompt = build_adversarial_security_prompt(
        repo_name=config.target_repo,
        issue=issue,
        po_output=po_output,
        architect_output=architect_output,
        routing=routing,
        diff_text=diff_text,
        repo_instructions_source=repo_instructions_source,
        repo_instructions=repo_instructions,
        phase_skill=phase_skill,
    )

    registry = frontier_registry or default_frontier_registry
    if provider_override is not None:
        provider = provider_override
    else:
        provider_opts = adv_cfg.provider_options(adv_cfg.provider)
        provider = registry.create(adv_cfg.provider, options=provider_opts)

    resolved_model = provider.normalize_model(adv_cfg.model)
    resolved_effort = provider.normalize_effort(adv_cfg.effort)
    _emit_progress(
        on_event,
        "adversarial_security_started",
        role=RoleName.ADVERSARIAL_SECURITY.value,
        provider=provider.name,
        model=resolved_model,
        effort=resolved_effort,
        paths_hit=routing.adversarial_security_paths_hit,
        reasons=routing.adversarial_security_reasons,
    )

    request = FrontierTurnRequest(
        prompt=prompt,
        worktree_path=handle.worktree_path,
        model=resolved_model,
        effort=resolved_effort,
        json_schema=adversarial_security_json_schema(),
        required_keys=("decision", "summary"),
        timeout_seconds=adv_cfg.timeout_seconds,
        read_only=True,
        skill_name=phase_skill.name if phase_skill is not None else "",
        skill_path=(phase_skill.path or "") if phase_skill is not None else "",
        repo_name=config.target_repo,
        stage=RoleName.ADVERSARIAL_SECURITY.value,
    )
    result = provider.run_turn(request, on_event=on_event)
    review_output, audit_decision = _parse_adversarial_security_payload(result.payload)
    model_label = f"{result.provider}/{result.model} ({result.effort})"
    transcript: list[dict[str, Any]] = [
        {"role": "user", "content": prompt[:12_000]},
        {
            "role": "assistant",
            "content": (
                result.raw_text[:16_000]
                if result.raw_text
                else json.dumps(result.payload, indent=2)
            ),
        },
    ]
    if result.raw_stderr.strip():
        transcript.append({"role": "stderr", "content": result.raw_stderr[:4_000]})
    return review_output, transcript, result.usage, model_label, audit_decision


def run_code_reviewer(
    gateway: LLMGateway,
    config: FactoryConfig,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    issue: GitHubIssue,
    po_output: ProductOwnerOutput | None,
    architect_output: ArchitectOutput,
    budget: CostBudgetTracker,
    phase_skill: ResolvedPhaseSkill | None = None,
) -> tuple[CodeReviewOutput, list[dict[str, Any]], TokenUsage]:
    """Convenience wrapper for running the core Code Quality Reviewer."""
    return run_specialist_reviewer(
        role=RoleName.CODE_REVIEWER,
        gateway=gateway,
        config=config,
        workspace=workspace,
        handle=handle,
        issue=issue,
        po_output=po_output,
        architect_output=architect_output,
        budget=budget,
        phase_skill=phase_skill,
    )


def _discover_repo_architecture_docs(worktree_path: Path, *, max_docs: int = 12) -> list[str]:
    """List relative paths of top-level or docs/ architecture/design markdown files (paths only)."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        if len(found) >= max_docs or not p.is_file():
            return
        try:
            rel = p.resolve().relative_to(worktree_path.resolve()).as_posix()
        except ValueError:
            return
        if rel not in seen:
            seen.add(rel)
            found.append(rel)

    for top_name in ("ARCHITECTURE.md", "DESIGN.md", "docs/ARCHITECTURE.md", "docs/DESIGN.md"):
        _add(worktree_path / top_name)

    for arch_dir_rel in ("docs/architecture", "docs/design", "docs/adr"):
        arch_dir = worktree_path / arch_dir_rel
        if arch_dir.is_dir():
            for child in sorted(arch_dir.glob("*.md")):
                _add(child)
                if len(found) >= max_docs:
                    break
    return found


def _format_repo_architecture_block(
    handle: WorkspaceHandle,
    target_config: TargetRepoConfig | None,
    repo_instructions_source: str,
    repo_instructions: str,
    *,
    max_instructions_chars: int = 6000,
) -> str:
    """Format compact target-repo architecture rules, layer order, invariants, and doc paths for Accept."""
    sections: list[str] = []
    if repo_instructions.strip():
        src_label = repo_instructions_source or "AGENTS.md"
        body = repo_instructions.strip()
        if len(body) > max_instructions_chars:
            body = body[:max_instructions_chars].rstrip() + "\n...(truncated)"
        sections.append(f"### Repository Instructions (`{src_label}`)\n{body}")

    if target_config is not None:
        meta_lines: list[str] = [f"- **Detected Stack:** `{target_config.stack}`"]
        if target_config.refinement.layer_order:
            meta_lines.append(
                "- **Layer / Dependency Order:** "
                + " -> ".join(f"`{layer}`" for layer in target_config.refinement.layer_order)
            )
        if target_config.refinement.standing_invariants:
            meta_lines.append("- **Standing Repository Invariants:**")
            for inv in target_config.refinement.standing_invariants[:12]:
                meta_lines.append(f"  - {inv}")
        boundaries = list(
            dict.fromkeys(
                list(target_config.refinement.frozen_boundaries)
                + list(target_config.protected_paths)
            )
        )
        if boundaries:
            meta_lines.append(
                "- **Frozen / Protected Boundaries:** "
                + ", ".join(f"`{p}`" for p in boundaries[:15])
            )
        if target_config.conformance_suites:
            meta_lines.append(
                "- **Conformance Suites:** "
                + ", ".join(f"`{p}`" for p in target_config.conformance_suites[:8])
            )
        if len(meta_lines) > 1:
            sections.append("### Target Repo Contract (`.vibefab.yml`)\n" + "\n".join(meta_lines))

    arch_docs = _discover_repo_architecture_docs(handle.worktree_path)
    if arch_docs:
        sections.append(
            "### Architecture & Design Docs Available (`read_file` if relevant)\n"
            + "\n".join(f"- `{p}`" for p in arch_docs)
        )

    if not sections:
        return ""
    return "## Target Repository Architecture, Rules & Boundaries\n" + "\n\n".join(sections)


def run_internal_uat(
    gateway: LLMGateway,
    config: FactoryConfig,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    issue: GitHubIssue,
    po_output: ProductOwnerOutput | None,
    review_bundle: SpecialistReviewBundle,
    qa_output: QATestOutput,
    existing_pr: PullRequestInfo | None,
    budget: CostBudgetTracker,
    on_event: ProgressCallback | None = None,
    phase_skill: ResolvedPhaseSkill | None = None,
    rework_cycle: int = 0,
    previous_uat: InternalUATOutput | None = None,
    parent_story_context: str = "",
    target_config: TargetRepoConfig | None = None,
    repo_instructions_source: str = "",
    repo_instructions: str = "",
) -> tuple[InternalUATOutput, list[dict[str, Any]], TokenUsage]:
    role = RoleName.INTERNAL_UAT
    toolbox = WorkspaceToolbox(
        workspace=workspace,
        handle=handle,
        allowed_tools=READ_ONLY_TOOLS,
        command_timeout_seconds=config.guardrails.command_timeout_seconds,
    )
    changed_files_block, diff_block = _format_review_diff_block(workspace, handle)
    ac_list = po_output.acceptance_criteria if po_output is not None else []
    sandbox_env_payload, sandbox_env_block = _format_sandbox_environment_block(
        handle, target_config
    )
    repo_arch_block = _format_repo_architecture_block(
        handle,
        target_config,
        repo_instructions_source,
        repo_instructions,
    )
    qa_compact: dict[str, Any] = {
        "decision": qa_output.decision,
        "summary": qa_output.summary,
        "notes": qa_output.notes,
        **(
            {"sandbox_environment": sandbox_env_payload}
            if sandbox_env_payload is not None
            else {}
        ),
        "commands": [
            {
                "name": ev.name,
                "command": ev.command,
                "exit_code": ev.exit_code,
                **(
                    {"output_summary": _compact_command_output_summary(ev.stdout)}
                    if ev.stdout.strip()
                    else {}
                ),
                **({"hygiene_warnings": ev.hygiene_warnings} if ev.hygiene_warnings else {}),
                **({"slow_tests": ev.slow_tests} if ev.slow_tests else {}),
            }
            for ev in qa_output.command_evidence
        ],
        "failures": qa_output.failures,
    }
    hygiene_block = format_hygiene_warnings_block(qa_output.command_evidence)
    ui_summary_block = format_ui_verification_summary(qa_output.ui_verification)
    if qa_output.ui_verification is not None:
        qa_compact["ui_verification"] = {
            "mode": qa_output.ui_verification.mode,
            "backend": qa_output.ui_verification.backend,
            "executed": qa_output.ui_verification.executed,
            "passed": qa_output.ui_verification.passed,
            "summary": qa_output.ui_verification.summary,
            "console_errors": qa_output.ui_verification.console_errors[:5],
            "page_errors": qa_output.ui_verification.page_errors[:5],
            "screenshots": [s.filename for s in qa_output.ui_verification.screenshots],
        }
    prior_uat_block = ""
    if rework_cycle >= 1 and previous_uat is not None and previous_uat.decision == "reject":
        unmet_lines = [
            f"- UNMET: {c.criterion} ({c.evidence})"
            + (f" [file: {c.file_path}]" if c.file_path else "")
            + (f" -> Fix: {c.required_fix}" if c.required_fix else "")
            for c in previous_uat.criteria_results
            if not c.passed
        ]
        misaligned_lines = [
            f"- MISALIGNED: {c.criterion} ({c.evidence})"
            + (f" [file: {c.file_path}]" if c.file_path else "")
            + (f" -> Fix: {c.required_fix}" if c.required_fix else "")
            for c in previous_uat.alignment_checks
            if not c.passed
        ]
        prior_lines = unmet_lines + misaligned_lines
        prior_uat_block = (
            f"## Previous Accept Findings (Rework Verification — Cycle {rework_cycle})\n"
            f"Prior Feedback: {previous_uat.feedback or previous_uat.summary}\n"
            + ("\n".join(prior_lines) + "\n" if prior_lines else "")
            + "\nVerify that every previously unmet criterion or alignment issue above is now "
            "satisfied without moving the goalposts on checks that already passed.\n\n"
        )
    user_prompt = (
        f"# Accept & Alignment Gate for Issue #{issue.number}: {issue.title}\n\n"
        f"## Original Issue Body\n{issue.body}\n\n"
        + (f"{parent_story_context.strip()}\n\n" if parent_story_context.strip() else "")
        + (f"{repo_arch_block}\n\n" if repo_arch_block else "")
        + f"## Out-of-Band Review Feedback (if any)\n{_format_external_feedback(issue, existing_pr)}\n\n"
        + prior_uat_block
        + "## Acceptance Criteria\n"
        + ("\n".join(f"- {c}" for c in ac_list) or "(evaluate directly against issue body)")
        + f"\n\n## Specialist Review Summary\n{json.dumps(review_bundle.model_dump(), indent=2)}\n\n"
        f"## QA Evidence\n{json.dumps(qa_compact, indent=2)}\n\n"
        + (
            f"## Active Sandbox Services & Injected Environment\n{sandbox_env_block}\n\n"
            if sandbox_env_block
            else ""
        )
        + (
            f"## Verification Hygiene Alerts\n{hygiene_block}\n\n"
            if hygiene_block
            else ""
        )
        + (
            f"## Headless UI Verification Summary\n{ui_summary_block}\n\n"
            if ui_summary_block
            else ""
        )
        + f"{changed_files_block}\n\n{diff_block}\n\n"
        "Verify:\n"
        "1. Every Acceptance Criterion strictly (`criteria_results`), AND\n"
        "2. Fit against the full issue hierarchy (up to the root User Story), repository architecture, "
        "layer boundaries, standing invariants, and surrounding repo wiring (`alignment_checks`).\n"
        "Use `read_file`/`search_code`/`list_files` if you need to check callers, wiring, or "
        "referenced architecture docs beyond the inline diff preview. If you reject, state the "
        "exact `file_path` and minimal `required_fix` for every failed item so Build can fix it "
        "directly without wandering. Output your InternalUATOutput JSON."
    )
    output, transcript, usage = run_structured_role_loop(
        gateway=gateway,
        role=role,
        model_config=config.role_config(role),
        system_prompt=compose_phase_system_prompt(role, phase_skill),
        user_prompt=user_prompt,
        budget=budget,
        schema_cls=InternalUATOutput,
        toolbox=toolbox,
        on_event=on_event,
    )
    if any(not item.passed for item in output.criteria_results) or any(
        not item.passed for item in output.alignment_checks
    ):
        output.decision = "reject"
    return output, transcript, usage
