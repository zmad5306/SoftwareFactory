"""Tiered local-first merge-conflict resolution helpers (Tier 1 local + Tier 2 scoped Frontier)."""

from __future__ import annotations

import ast
import json
import logging
from collections.abc import Callable
from typing import Any

from vibefab.config import FactoryConfig, FallbackConfig, TargetRepoConfig
from vibefab.llm import LLMGateway, ProgressCallback, run_structured_role_loop
from vibefab.models import (
    CommandEvidence,
    DeveloperOutput,
    GitHubIssue,
    MergeConflictFile,
    MergeConflictInfo,
    RoleName,
    TokenUsage,
)
from vibefab.roles.prompts import CONFLICT_RESOLUTION_SYSTEM_PROMPT
from vibefab.roles.runner import _format_conflict_block, format_verification_failures
from vibefab.router import extract_path_hints
from vibefab.routing import _normalize_rel_path, find_matching_paths
from vibefab.safety import (
    CostBudgetTracker,
    EnvironmentToolchainError,
    compute_failure_fingerprint,
    detect_environment_toolchain_error,
)
from vibefab.tools import WRITE_EXEC_TOOLS, WorkspaceToolbox
from vibefab.unblock import FallbackUnblockResult, run_fallback_cli
from vibefab.workspace.base import WorkspaceHandle, WorkspaceRunner
from vibefab.workspace.git_worktree import count_conflict_hunks_and_lines

logger = logging.getLogger(__name__)


def refresh_live_conflict_info(
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    prior_conflict_info: MergeConflictInfo | None,
) -> MergeConflictInfo | None:
    """Re-scan live unresolved conflict markers on disk and recompute accurate hunk/line counts."""
    live_paths = workspace.find_unresolved_conflicts(handle)
    if not live_paths:
        return None

    conflict_files: list[MergeConflictFile] = []
    for rel_path in live_paths:
        full_path = handle.worktree_path / rel_path
        snippet = ""
        hunk_count = 0
        conflict_lines = 0
        if full_path.is_file():
            try:
                full_text = full_path.read_text(encoding="utf-8", errors="replace")
                hunk_count, conflict_lines = count_conflict_hunks_and_lines(full_text)
                snippet = full_text[:8000]
            except OSError:
                snippet = "<unreadable binary or missing file>"
        conflict_files.append(
            MergeConflictFile(
                path=rel_path,
                content_snippet=snippet,
                hunk_count=hunk_count,
                conflict_lines=conflict_lines,
            )
        )

    return MergeConflictInfo(
        base_branch=(
            prior_conflict_info.base_branch
            if prior_conflict_info is not None and prior_conflict_info.base_branch
            else handle.base_branch
        ),
        conflicting_files=conflict_files,
        auto_resolved_files=(
            list(prior_conflict_info.auto_resolved_files)
            if prior_conflict_info is not None
            else []
        ),
        main_recent_commits=(
            prior_conflict_info.main_recent_commits if prior_conflict_info is not None else ""
        ),
        raw_output=(prior_conflict_info.raw_output if prior_conflict_info is not None else ""),
    )


def guarded_conflict_patterns(target_config: TargetRepoConfig) -> list[str]:
    """Return combined protected_paths + frozen_boundaries globs that conflict passes must not violate."""
    return list(
        dict.fromkeys(
            [
                *target_config.protected_paths,
                *target_config.refinement.frozen_boundaries,
            ]
        )
    )


def find_unauthorized_protected_changes(
    *,
    changed_before: list[str],
    changed_after: list[str],
    conflicting_paths: list[str],
    issue: GitHubIssue,
    target_config: TargetRepoConfig,
) -> list[str]:
    """Return any protected/frozen paths modified during conflict resolution without authorization."""
    guarded = guarded_conflict_patterns(target_config)
    if not guarded:
        return []
    issue_hints = extract_path_hints(f"{issue.title or ''}\n{issue.body or ''}")
    authorized = {
        _normalize_rel_path(p)
        for p in (*changed_before, *conflicting_paths, *issue_hints)
        if str(p).strip()
    }
    newly_touched = sorted(
        {
            _normalize_rel_path(p)
            for p in changed_after
            if str(p).strip() and _normalize_rel_path(p) not in authorized
        }
    )
    if not newly_touched:
        return []
    return find_matching_paths(newly_touched, guarded)


def _unauthorized_denied_globs(
    *,
    changed_before: list[str],
    conflicting_paths: list[str],
    issue: GitHubIssue,
    target_config: TargetRepoConfig,
) -> list[str] | None:
    """Return guarded globs that do NOT cover any authorized path, for proactive toolbox blocking."""
    guarded = guarded_conflict_patterns(target_config)
    if not guarded:
        return None
    issue_hints = extract_path_hints(f"{issue.title or ''}\n{issue.body or ''}")
    authorized = sorted(
        {
            _normalize_rel_path(p)
            for p in (*changed_before, *conflicting_paths, *issue_hints)
            if str(p).strip()
        }
    )
    denied: list[str] = []
    for pat in guarded:
        if not find_matching_paths(authorized, [pat]):
            denied.append(pat)
    return denied or None


def resolve_conflict_compile_steps(target_config: TargetRepoConfig) -> list[tuple[str, str]]:
    """Select fast compile/typecheck (or lint fallback) commands to verify a conflict-free merge."""
    cmds = target_config.commands
    compile_steps = [
        (name, cmd.strip())
        for name, cmd in (("build", cmds.build), ("typecheck", cmds.typecheck))
        if cmd and cmd.strip()
    ]
    if compile_steps:
        return compile_steps
    if cmds.lint and cmds.lint.strip():
        return [("lint", cmds.lint.strip())]
    return []


def run_conflict_compile_checks(
    *,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    target_config: TargetRepoConfig,
    resolved_paths: list[str],
    timeout: int,
    on_event: ProgressCallback | None = None,
) -> tuple[list[CommandEvidence], list[str], list[str], bool]:
    """Verify zero unresolved conflict markers and clean compilation after conflict resolution."""
    evidence: list[CommandEvidence] = []
    failures: list[str] = []

    unresolved = workspace.find_unresolved_conflicts(handle)
    if unresolved:
        failures.append(f"Unresolved merge conflicts remain in: {', '.join(unresolved)}")

    steps = resolve_conflict_compile_steps(target_config)
    for idx, (step_name, cmd) in enumerate(steps, start=1):
        if on_event is not None:
            on_event(
                {
                    "type": "dev_command_started",
                    "role": RoleName.BUILD.value,
                    "name": step_name,
                    "command": cmd,
                    "index": idx,
                    "total": len(steps),
                }
            )
        ev = workspace.run_command(handle, command=cmd, name=step_name, timeout_seconds=timeout)
        evidence.append(ev)
        if on_event is not None:
            on_event(
                {
                    "type": "dev_command_completed",
                    "role": RoleName.BUILD.value,
                    "name": ev.name,
                    "command": ev.command,
                    "index": idx,
                    "total": len(steps),
                    "exit_code": ev.exit_code,
                    "passed": ev.passed,
                    "duration_seconds": ev.duration_seconds,
                }
            )
        toolchain_diagnosis = detect_environment_toolchain_error(ev)
        if toolchain_diagnosis is not None:
            detail = (ev.stderr or ev.stdout).strip()[:400]
            detail_suffix = f"\nOutput snippet: {detail}" if detail else ""
            raise EnvironmentToolchainError(
                f"Environment toolchain error during conflict verification `{step_name}` "
                f"(`{ev.command}`, exit {ev.exit_code}): {toolchain_diagnosis}.{detail_suffix}"
            )
        if not ev.passed:
            failures.append(
                f"Command `{ev.name}` (`{ev.command}`) exited with code {ev.exit_code}"
            )

    # Zero-cost Python syntax check when no build/typecheck/lint command is configured.
    if not steps and not unresolved:
        for rel_path in resolved_paths:
            if not rel_path.endswith(".py"):
                continue
            full_path = handle.worktree_path / rel_path
            if not full_path.is_file():
                continue
            try:
                source = full_path.read_text(encoding="utf-8", errors="replace")
                ast.parse(source, filename=rel_path)
            except SyntaxError as exc:
                failures.append(
                    f"Python syntax error in resolved file `{rel_path}` (line {exc.lineno}): {exc.msg}"
                )

    return evidence, failures, unresolved, (not failures)


def build_local_conflict_prompt(
    *,
    issue: GitHubIssue,
    handle: WorkspaceHandle,
    conflict_info: MergeConflictInfo,
    target_config: TargetRepoConfig,
    attempt: int,
    max_attempts: int,
    prior_feedback: str = "",
    repo_instructions: str = "",
) -> str:
    """Build a compact, narrow prompt for Tier-1 local conflict resolution."""
    compile_steps = resolve_conflict_compile_steps(target_config)
    compile_block = (
        "\n".join(f"- `{name}`: `{cmd}`" for name, cmd in compile_steps)
        if compile_steps
        else "(no explicit build/typecheck command configured — ensure clean syntax and zero conflict markers)"
    )
    sections: list[str] = [
        f"# Merge Conflict Resolution — Issue #{issue.number}: {issue.title} "
        f"(Local Tier-1 Attempt {attempt}/{max_attempts})",
        f"Branch: `{handle.branch_name}` synced with `origin/{conflict_info.base_branch}`\n"
        f"Remaining conflicts: {conflict_info.file_count} file(s), "
        f"{conflict_info.total_hunks} hunk(s), {conflict_info.total_conflict_lines} line(s)",
    ]
    if conflict_info.auto_resolved_files:
        sections.append(
            "## Already Auto-Resolved Mechanical Lockfiles (Tier-0)\n"
            + "\n".join(f"- `{p}` (already resolved & staged)" for p in conflict_info.auto_resolved_files)
        )
    if prior_feedback.strip():
        sections.append(f"## Previous Attempt Failure Feedback\n{prior_feedback.strip()[:4000]}")
    sections.append(
        "## PR Intent Summary (For Reconciling Conflicts Only — Do NOT Implement Rework Yet)\n"
        + (issue.body.strip()[:1500] or "(no issue body)")
    )
    if repo_instructions.strip():
        sections.append("## Repository Instructions (Excerpt)\n" + repo_instructions.strip()[:2000])
    sections.append(
        f"## Active Merge Conflicts (`zdiff3` Markers)\n{_format_conflict_block(conflict_info)}"
    )
    sections.append(
        "## Required Compile/Syntax Checks (Must Pass With Zero Conflict Markers)\n"
        + compile_block
    )
    sections.append(
        "## Instructions\n"
        "1. Resolve EVERY conflict marker (`<<<<<<<`, `|||||||`, `=======`, `>>>>>>>`) across the "
        "conflicting files above, preserving BOTH `main`'s changes and this PR's intended behavior.\n"
        "2. Run the compile/check command(s) above via `run_command` to confirm clean compilation.\n"
        "3. Do NOT implement Merge Gate rework items yet — stop as soon as all conflict markers are "
        "gone and compilation succeeds, then emit your DeveloperOutput JSON."
    )
    return "\n\n".join(sections)


def run_local_conflict_resolver(
    *,
    gateway: LLMGateway,
    config: FactoryConfig,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    target_config: TargetRepoConfig,
    issue: GitHubIssue,
    conflict_info: MergeConflictInfo,
    budget: CostBudgetTracker,
    attempt: int,
    max_attempts: int,
    changed_before: list[str],
    prior_feedback: str = "",
    repo_instructions: str = "",
    on_event: ProgressCallback | None = None,
) -> tuple[DeveloperOutput, list[dict[str, Any]], TokenUsage, list[str]]:
    """Run one narrow Tier-1 local LLM attempt strictly focused on resolving merge conflicts."""
    timeout = min(
        config.guardrails.command_timeout_seconds,
        target_config.timeouts.command_seconds,
    )
    conflicting_paths = [cf.path for cf in conflict_info.conflicting_files]
    denied_globs = _unauthorized_denied_globs(
        changed_before=changed_before,
        conflicting_paths=conflicting_paths,
        issue=issue,
        target_config=target_config,
    )
    toolbox = WorkspaceToolbox(
        workspace=workspace,
        handle=handle,
        allowed_tools=WRITE_EXEC_TOOLS,
        command_timeout_seconds=timeout,
        denied_write_globs=denied_globs,
    )
    user_prompt = build_local_conflict_prompt(
        issue=issue,
        handle=handle,
        conflict_info=conflict_info,
        target_config=target_config,
        attempt=attempt,
        max_attempts=max_attempts,
        prior_feedback=prior_feedback,
        repo_instructions=repo_instructions,
    )

    model_cfg = config.role_config(RoleName.BUILD)
    if attempt > 1 and model_cfg.retry_reasoning_effort:
        model_cfg = model_cfg.model_copy(
            update={"reasoning_effort": model_cfg.retry_reasoning_effort}
        )

    latest_evidence: list[CommandEvidence] = []
    latest_failures: list[str] = []
    latest_unresolved: list[str] = list(conflicting_paths)
    last_verified_mutation: int | None = None
    last_verified_passed = False
    last_fp = ""
    same_streak = 0
    max_same = config.guardrails.max_consecutive_same_local_failures

    def _run_verify() -> tuple[bool, str]:
        nonlocal latest_evidence, latest_failures, latest_unresolved
        nonlocal last_verified_mutation, last_verified_passed
        budget.check()
        ev, fails, unres, passed = run_conflict_compile_checks(
            workspace=workspace,
            handle=handle,
            target_config=target_config,
            resolved_paths=conflicting_paths,
            timeout=timeout,
            on_event=on_event,
        )
        latest_evidence = ev
        latest_failures = fails
        latest_unresolved = unres
        last_verified_mutation = toolbox.mutation_count
        last_verified_passed = passed
        if passed:
            return True, ""
        msg = format_verification_failures(
            header="Merge Conflict Resolution Check Failed",
            summary=(
                "Conflict resolution is not yet clean. Remove all remaining conflict markers "
                "and fix any compilation errors below before finishing."
            ),
            failures=fails,
            evidence=ev,
        )
        return False, msg

    def _completion_gate() -> str | None:
        nonlocal last_fp, same_streak
        budget.check()
        if last_verified_mutation is not None and last_verified_mutation == toolbox.mutation_count:
            return None
        passed, failure_msg = _run_verify()
        if passed:
            same_streak = 0
            last_fp = ""
            return None
        fp = compute_failure_fingerprint(
            "conflict_resolution",
            latest_failures,
            failure_msg,
            worktree_root=handle.worktree_path,
        )
        if fp == last_fp:
            same_streak += 1
        else:
            same_streak = 1
            last_fp = fp
        if max_same > 0 and same_streak >= max_same:
            return None
        return failure_msg

    output, transcript, usage = run_structured_role_loop(
        gateway=gateway,
        role=RoleName.BUILD,
        model_config=model_cfg,
        system_prompt=CONFLICT_RESOLUTION_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        budget=budget,
        schema_cls=DeveloperOutput,
        toolbox=toolbox,
        on_event=on_event,
        completion_gate=_completion_gate,
    )

    if last_verified_mutation is None or last_verified_mutation != toolbox.mutation_count:
        _run_verify()

    output.files_changed = sorted(set(output.files_changed) | set(workspace.get_changed_files(handle)))
    output.conflicts_resolved = len(latest_unresolved) == 0
    output.local_checks_passed = last_verified_passed
    output.command_evidence = latest_evidence
    output.failures = latest_failures
    return output, transcript, usage, latest_unresolved


def build_frontier_conflict_resolve_prompt(
    *,
    issue: GitHubIssue,
    handle: WorkspaceHandle,
    conflict_info: MergeConflictInfo,
    target_config: TargetRepoConfig,
    escalation_reason: str,
    repo_instructions: str = "",
) -> str:
    """Build a strictly scoped Frontier prompt to reconcile heavy merge conflicts ONLY."""
    compile_steps = resolve_conflict_compile_steps(target_config)
    compile_block = (
        "\n".join(f"- `{name}`: `{cmd}`" for name, cmd in compile_steps)
        if compile_steps
        else "(no explicit build/typecheck command configured — ensure clean syntax and zero conflict markers)"
    )
    guarded = guarded_conflict_patterns(target_config)
    file_list = "\n".join(
        f"- `{cf.path}` ({cf.hunk_count} hunk(s), {cf.conflict_lines} line(s))"
        for cf in conflict_info.conflicting_files
    )
    sections: list[str] = [
        f"# Scoped Merge Conflict Resolution — Issue #{issue.number}: {issue.title}",
        "You are performing a **strictly scoped merge-conflict resolution pass** inside an existing "
        f"git worktree on branch `{handle.branch_name}` after merging `origin/{conflict_info.base_branch}`.",
        f"Why Frontier conflict assist was invoked: {escalation_reason}",
        f"Conflict summary: {conflict_info.file_count} file(s), "
        f"{conflict_info.total_hunks} hunk(s), {conflict_info.total_conflict_lines} line(s).\n"
        f"Conflicting files:\n{file_list}",
    ]
    if conflict_info.auto_resolved_files:
        sections.append(
            "## Auto-Resolved Mechanical Lockfiles (Already Staged)\n"
            + "\n".join(f"- `{p}`" for p in conflict_info.auto_resolved_files)
        )
    if conflict_info.main_recent_commits:
        sections.append(
            f"## Recent Commits on `origin/{conflict_info.base_branch}`\n"
            f"```\n{conflict_info.main_recent_commits}\n```"
        )
    sections.append(
        "## PR Intent Context (Read-Only Reference — Do NOT Implement Rework Tasks)\n"
        + (issue.body.strip()[:2500] or "(no issue body)")
    )
    if repo_instructions.strip():
        sections.append("## Repository Instructions\n" + repo_instructions.strip()[:3000])
    if guarded:
        sections.append(
            "## Protected / Frozen Paths (DO NOT Modify Unless Actively In Conflict)\n"
            + json.dumps(guarded)
        )
    sections.append(
        "## Required Compile/Check Commands (Must Exit 0)\n" + compile_block
    )
    sections.append(
        "## Strict Scope & Completion Rules\n"
        f"1. Reconcile ALL git merge conflicts with `origin/{conflict_info.base_branch}` across the "
        "conflicting files (inspect `zdiff3` `<<<<<<<` / `|||||||` / `=======` / `>>>>>>>` blocks), "
        "preserving BOTH `main`'s changes and this PR's intent.\n"
        "2. Ensure ZERO conflict markers remain anywhere in the worktree and run the compile/check "
        "command(s) above until they exit 0 cleanly.\n"
        "3. **DO NOT implement unrelated Merge Gate rework tasks, new features, or refactors** — "
        "stop immediately once the merge is clean and compiling so the local Build worker can "
        "execute the actual rework steps on a conflict-free branch.\n"
        "4. Do NOT modify protected/frozen paths that are not in conflict, and do NOT run "
        "`git push`, `git checkout -- .`, or modify files outside this worktree.\n"
        "5. When finished, output a concise plain-text summary of how the conflicts were resolved."
    )
    return "\n\n".join(sections)


def run_frontier_conflict_resolve(
    *,
    config: FallbackConfig,
    issue: GitHubIssue,
    handle: WorkspaceHandle,
    conflict_info: MergeConflictInfo,
    target_config: TargetRepoConfig,
    escalation_reason: str,
    repo_instructions: str = "",
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> FallbackUnblockResult:
    """Invoke the configured Frontier CLI provider strictly scoped to resolving merge conflicts."""
    prompt = build_frontier_conflict_resolve_prompt(
        issue=issue,
        handle=handle,
        conflict_info=conflict_info,
        target_config=target_config,
        escalation_reason=escalation_reason,
        repo_instructions=repo_instructions,
    )
    return run_fallback_cli(
        config=config,
        prompt=prompt,
        worktree_path=handle.worktree_path,
        event_type="conflict_frontier_started",
        event_reason=escalation_reason,
        on_event=on_event,
    )
