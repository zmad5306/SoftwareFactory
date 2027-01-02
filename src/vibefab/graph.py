"""LangGraph stateful cyclic workflow with pre-review QA gate and conditional specialist reviewers."""

from __future__ import annotations

import logging
import re
import sqlite3
import subprocess
import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypedDict, cast

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig, ResolvedSandboxConfig, TargetRepoConfig
from vibefab.conflict_resolver import (
    find_unauthorized_protected_changes,
    refresh_live_conflict_info,
    run_conflict_compile_checks,
    run_frontier_conflict_resolve,
    run_local_conflict_resolver,
)
from vibefab.coordination import (
    FactoryPauseController,
    RepoCoordinator,
    ResumeCheckpointBox,
    RunCancelledError,
    RunSuspendedError,
    check_pause_or_cancel,
    run_execution_control,
    run_log_context,
)
from vibefab.frontier import FrontierProvider, FrontierProviderRegistry
from vibefab.github_client import STATUS_COMMENT_MARKER, STATUS_COMMENT_MARKERS, GitHubControlPlane
from vibefab.integrity import format_integrity_report_markdown, run_diff_integrity_guards
from vibefab.llm import LLMGateway, StructuredOutputParseError
from vibefab.models import (
    ArchitectOutput,
    CodeReviewOutput,
    DeveloperOutput,
    GitHubIssue,
    InternalUATOutput,
    ParsedIssueMetadata,
    PlanRouteDecision,
    PreBuildRouteDecision,
    PreMergeRouteDecision,
    ProductOwnerOutput,
    PullRequestInfo,
    QATestOutput,
    RoleName,
    RunRouterDecisions,
    RunSummary,
    SpecialistReviewBundle,
    StatusLabel,
    TokenUsage,
    UIVerificationReport,
)
from vibefab.plan_cache import (
    compute_plan_input_fingerprint,
    invalidate_cached_plan,
    load_cached_plan,
    resolve_base_branch_sha,
    save_cached_plan,
)
from vibefab.rescope.base import RescopeProvider, RescopeProviderRegistry
from vibefab.rescope.executor import (
    execute_rescope,
    is_parent_acceptance_followup,
    parse_split_from,
)
from vibefab.roles.runner import (
    _run_deterministic_checks,
    format_verification_failures,
    run_adversarial_security_review,
    run_architect,
    run_developer,
    run_frontier_architect,
    run_internal_uat,
    run_product_owner,
    run_qa_tester,
    run_specialist_reviewer,
)
from vibefab.router import (
    compute_split_depth,
    evaluate_plan_route,
    evaluate_pre_build_route,
    evaluate_pre_merge_route,
    is_heavy_merge_conflict,
    should_suppress_standalone_adversarial_security,
)
from vibefab.routing import plan_specialist_reviews
from vibefab.safety import (
    BudgetExceededError,
    CostBudgetTracker,
    EnvironmentToolchainError,
    compute_diff_fingerprint,
    compute_failure_fingerprint,
)
from vibefab.self_heal import (
    SELF_HEAL_COMMENT_MARKER,
    assess_failure_for_self_heal,
    format_needs_human_summary,
)
from vibefab.skills import RepoSkillValidationReport, ResolvedPhaseSkill
from vibefab.uat.base import ExternalUATProvider, UATProviderRegistry
from vibefab.uat.executor import (
    count_prior_uat_rejections,
    execute_external_uat,
    execute_local_auto_merge,
)
from vibefab.ui_verification import format_ui_verification_summary
from vibefab.unblock import FallbackUnblockError, run_fallback_unblock
from vibefab.verification_hygiene import format_hygiene_warnings_block
from vibefab.workspace.base import (
    WIP_CHECKPOINT_COMMIT_PREFIX,
    WorkspaceHandle,
    WorkspaceRunner,
)

logger = logging.getLogger(__name__)


def _git_head_sha(worktree_path: Path) -> str:
    """Return short/full git HEAD SHA for verified evidence headers, or empty string."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except Exception:  # noqa: BLE001
        pass
    return ""

BUILD_STEP_TRAILER_PREFIX = "VibeFab-Build-Step:"


def _format_build_step_checkpoint_message(
    step_index: int,
    total_steps: int,
    step_id: str,
    title: str,
) -> str:
    """Format a local WIP checkpoint commit message with a machine-readable step trailer."""
    clean_title = " ".join((title or step_id).split()).strip()
    clean_id = step_id.strip() or f"step-{step_index}"
    return (
        f"wip(step-{step_index}/{total_steps}): {clean_title}\n\n"
        f"{BUILD_STEP_TRAILER_PREFIX} {clean_id}"
    )


def _extract_build_step_trailer(commit_message: str) -> str:
    """Extract the `VibeFab-Build-Step:` trailer value from a commit message, if present."""
    prefix_lower = BUILD_STEP_TRAILER_PREFIX.lower()
    for raw_line in reversed((commit_message or "").splitlines()):
        stripped = raw_line.strip()
        if stripped.lower().startswith(prefix_lower):
            return stripped[len(BUILD_STEP_TRAILER_PREFIX) :].strip()
    return ""


def _resolve_branch_merge_base(worktree_path: Path, base_branch: str) -> str:
    """Resolve git merge-base commit SHA between base_branch and HEAD."""
    for ref in (f"origin/{base_branch}", base_branch):
        try:
            proc = subprocess.run(
                ["git", "merge-base", ref, "HEAD"],
                cwd=str(worktree_path),
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except Exception:  # noqa: BLE001
            continue
    return ""


def detect_checkpointed_build_steps(
    worktree_path: Path,
    base_branch: str,
    expected_step_ids: list[str],
) -> list[str]:
    """Detect an already-checkpointed ordered prefix of BuildSteps on a clean branch.

    Inspects `git log <base>..HEAD` for `VibeFab-Build-Step:` trailers. Fails closed (returns
    `[]`) if the worktree has uncommitted/untracked changes, if any commit on the branch lacks a
    step trailer, or if the committed step IDs do not match an ordered prefix of
    `expected_step_ids`.
    """
    if not expected_step_ids:
        return []
    try:
        status_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if status_proc.returncode != 0 or (status_proc.stdout or "").strip():
            return []
    except Exception:  # noqa: BLE001
        return []

    merge_base = _resolve_branch_merge_base(worktree_path, base_branch)
    if not merge_base:
        return []

    try:
        log_proc = subprocess.run(
            ["git", "log", "--reverse", "--format=%B%x1e", f"{merge_base}..HEAD"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if log_proc.returncode != 0:
            return []
    except Exception:  # noqa: BLE001
        return []

    raw_commits = [rec.strip() for rec in (log_proc.stdout or "").split("\x1e") if rec.strip()]
    if not raw_commits:
        return []

    # Collect the trailing contiguous suffix of commits carrying `VibeFab-Build-Step:` trailers.
    # On initial builds all commits are step checkpoints; on PR reworks (`is_rework=True`) or after
    # an escalation checkpoint, earlier non-step PR commits precede the active step checkpoints.
    trailing_rev: list[str] = []
    for commit_msg in reversed(raw_commits):
        step_id = _extract_build_step_trailer(commit_msg)
        if not step_id:
            break
        trailing_rev.append(step_id)

    found_ids = list(reversed(trailing_rev))
    if not found_ids or len(found_ids) > len(expected_step_ids):
        return []

    for idx, step_id in enumerate(found_ids):
        if step_id != expected_step_ids[idx]:
            return []
    return found_ids


def _squash_local_step_checkpoints(
    worktree_path: Path,
    base_branch: str,
    *,
    only_trailing_step_commits: bool = False,
) -> bool:
    """Soft-reset local unpushed `wip(step-...)` checkpoint commits so Publish creates one clean commit.

    On initial builds (`only_trailing_step_commits=False`), squashes all commits since `merge_base`
    when every commit is a step checkpoint. On PR reworks (`only_trailing_step_commits=True`),
    squashes ONLY the trailing contiguous `wip(step-...)` commits so prior PR commits stay intact
    without requiring a force-push.
    """
    merge_base = _resolve_branch_merge_base(worktree_path, base_branch)
    if not merge_base:
        return False

    try:
        log_proc = subprocess.run(
            ["git", "log", "--format=%B%x1e", f"{merge_base}..HEAD"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if log_proc.returncode != 0:
            return False
        commits = [rec.strip() for rec in (log_proc.stdout or "").split("\x1e") if rec.strip()]
        if not commits:
            return False

        def _is_wip_checkpoint(msg: str) -> bool:
            first_line = msg.splitlines()[0].strip() if msg.splitlines() else ""
            return (
                first_line.startswith("wip(step-")
                or first_line.startswith("wip(retry):")
                or first_line.startswith("wip(pause):")
                or first_line.startswith(WIP_CHECKPOINT_COMMIT_PREFIX)
                or bool(_extract_build_step_trailer(msg))
            )

        if only_trailing_step_commits:
            trailing_count = 0
            for msg in commits:
                if _is_wip_checkpoint(msg):
                    trailing_count += 1
                else:
                    break
            if trailing_count <= 0:
                return False
            reset_target = merge_base if trailing_count == len(commits) else f"HEAD~{trailing_count}"
        else:
            if not all(_is_wip_checkpoint(msg) for msg in commits):
                return False
            reset_target = merge_base

        reset_proc = subprocess.run(
            ["git", "reset", "--soft", reset_target],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        return reset_proc.returncode == 0
    except Exception:  # noqa: BLE001
        return False


_GATE_STAGE_RANK: dict[str, int] = {
    "build_verification": 1,
    "test": 2,
    "review": 3,
    "accept": 4,
    # Legacy gate names for resumed checkpoints
    "developer_verification": 1,
    "qa_tester": 2,
    "specialist_reviewers": 3,
    "internal_uat": 4,
}


_RUST_TEST_RESULT_RE = re.compile(
    r"test result:\s*(?:ok|FAILED)\.\s*(\d+)\s+passed;\s*(\d+)\s+failed;",
    re.IGNORECASE,
)
_PYTEST_FAILED_RE = re.compile(r"\b(\d+)\s+failed\b", re.IGNORECASE)
_PYTEST_PASSED_RE = re.compile(r"\b(\d+)\s+passed\b", re.IGNORECASE)
_GO_PASS_RE = re.compile(r"^---\s+PASS:", re.MULTILINE)
_GO_FAIL_RE = re.compile(r"^---\s+FAIL:", re.MULTILINE)
_COMPILE_ERROR_RE = re.compile(
    r"(?:could not compile|error\[E\d+\]|SyntaxError:|IndentationError:|error TS\d+:|"
    r"cannot find module|FAILED: build)",
    re.IGNORECASE,
)


def score_verification_outcome(
    evidence: list[Any],
    failures: list[str],
    *,
    passed: bool = False,
) -> tuple[int, int, int, str]:
    """Compute a language-generic monotonic score `(tier, -failed, passed, label)` for retry gating.

    Higher tuple = better workspace health:
    - tier 3: all checks passed
    - tier 2: compiled and executed tests (ranked by fewer failing tests, then more passing tests)
    - tier 1: non-compile check failure (e.g. lint/fmt only with no test summary)
    - tier 0: failed to compile / build (0 tests executed)
    """
    total_passed = 0
    total_failed = 0
    any_compile_error = False
    test_cmd_failed = False
    lint_cmd_failed = False

    for ev in evidence or []:
        name = str(getattr(ev, "name", "") or "").lower()
        exit_code = int(getattr(ev, "exit_code", 0) or 0)
        text = "\n".join(
            part
            for part in (
                str(getattr(ev, "output_tail", "") or ""),
                str(getattr(ev, "stdout", "") or ""),
                str(getattr(ev, "stderr", "") or ""),
            )
            if part
        )
        if exit_code != 0:
            if "test" in name:
                test_cmd_failed = True
            if "lint" in name or "fmt" in name or "clippy" in name:
                lint_cmd_failed = True
            if _COMPILE_ERROR_RE.search(text):
                any_compile_error = True

        rust_matches = _RUST_TEST_RESULT_RE.findall(text)
        if rust_matches:
            for p_str, f_str in rust_matches:
                total_passed += int(p_str)
                total_failed += int(f_str)
            continue

        go_p = len(_GO_PASS_RE.findall(text))
        go_f = len(_GO_FAIL_RE.findall(text))
        if go_p or go_f:
            total_passed += go_p
            total_failed += go_f
            continue

        if "test" in name or "pytest" in text.lower() or "vitest" in text.lower():
            p_m = _PYTEST_PASSED_RE.findall(text)
            f_m = _PYTEST_FAILED_RE.findall(text)
            if p_m:
                total_passed += int(p_m[-1])
            if f_m:
                total_failed += int(f_m[-1])

    if passed:
        return (3, 0, total_passed, "all checks passed")

    if total_passed + total_failed > 0:
        suffix = " (lint failed)" if (lint_cmd_failed and total_failed == 0) else ""
        return (
            2,
            -total_failed,
            total_passed,
            f"{total_passed} passed, {total_failed} failed{suffix}",
        )

    if any_compile_error or test_cmd_failed:
        return (0, -max(1, len(failures)), 0, "compile/build failed")

    return (1, -max(1, len(failures)), 0, f"{max(1, len(failures))} check failure(s)")


def _clear_retry_ratchet_state() -> FactoryGraphState:
    return {
        "best_retry_tree_sha": "",
        "best_retry_score": [],
        "best_retry_label": "",
        "best_retry_feedback": "",
        "best_retry_step_id": "",
        "consecutive_plateau_retries": 0,
    }


def _commit_state_checkpoint(
    ctx: PipelineContext,
    *,
    message: str,
    label: str,
) -> str:
    """Persist the current worktree state as a real git commit (and push to remote), returning commit SHA."""
    try:
        if not ctx.workspace.find_unresolved_conflicts(ctx.handle):
            committed = bool(ctx.workspace.commit_all(ctx.handle, message))
            head_sha = _git_head_sha(ctx.handle.worktree_path)
            if head_sha:
                if committed:
                    _try_push_checkpoint(ctx, label=label)
                return head_sha
    except Exception as exc:  # noqa: BLE001
        logger.debug("Falling back from commit checkpoint to tree snapshot (%s): %s", label, exc)
    snap_fn = getattr(ctx.workspace, "snapshot_worktree", None)
    if callable(snap_fn):
        return str(snap_fn(ctx.handle) or "").strip()
    return ""


def _clear_resolved_conflicts_if_clean(
    ctx: PipelineContext,
    *,
    run_id: str,
    stage: str,
) -> bool:
    """Clear `ctx.handle.conflict_info` and checkpoint `wip(merge-sync)` once all conflict markers are gone."""
    if ctx.handle.conflict_info is None:
        return False
    unresolved = ctx.workspace.find_unresolved_conflicts(ctx.handle)
    if unresolved:
        return False

    base_branch = ctx.handle.conflict_info.base_branch or ctx.handle.base_branch or "main"
    committed = False
    try:
        committed = bool(
            ctx.workspace.commit_all(
                ctx.handle,
                f"wip(merge-sync): resolve merge conflicts with {base_branch}",
            )
        )
        if committed:
            _try_push_checkpoint(ctx, label="merge-sync")
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Could not commit merge-sync checkpoint after clearing conflicts for issue #%d: %s",
            ctx.issue.number,
            exc,
        )

    ctx.handle.conflict_info = None
    logger.info(
        "Cleared resolved merge conflict_info for issue #%d after %s (checkpoint_committed=%s)",
        ctx.issue.number,
        stage,
        committed,
    )
    _emit_event(
        ctx,
        "merge_conflicts_cleared",
        run_id=run_id,
        issue_number=ctx.issue.number,
        stage=stage,
        base_branch=base_branch,
        checkpoint_committed=committed,
    )
    return True


def _snapshot_retry_baseline(
    ctx: PipelineContext,
    *,
    step_key: str,
    evidence: list[Any],
    failures: list[str],
    feedback: str,
) -> FactoryGraphState:
    tier, neg_fail, passed_cnt, label = score_verification_outcome(
        evidence, failures, passed=False
    )
    commit_sha = _commit_state_checkpoint(
        ctx,
        message=f"wip(retry): checkpoint baseline ({label})",
        label=f"retry-baseline ({label})",
    )
    if not commit_sha:
        return {}
    return {
        "best_retry_tree_sha": commit_sha,
        "best_retry_score": [tier, neg_fail, passed_cnt],
        "best_retry_label": label,
        "best_retry_feedback": feedback,
        "best_retry_step_id": step_key,
        "consecutive_plateau_retries": 0,
    }


def _recycle_sandbox_for_retry(ctx: PipelineContext, *, reason: str) -> None:
    """Recycle the main sandbox container between retry cycles so leaked PIDs cannot carry over."""
    recycle_fn = getattr(ctx.workspace, "recycle_container", None)
    if not callable(recycle_fn):
        return
    try:
        recycle_fn(ctx.handle, reason=reason)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to recycle sandbox container for issue #%d before retry (%s): %s",
            ctx.issue.number,
            reason,
            exc,
        )


def _apply_retry_regression_ratchet(
    ctx: PipelineContext,
    state: FactoryGraphState,
    *,
    step_key: str,
    output: DeveloperOutput,
    new_feedback: str,
) -> tuple[str, FactoryGraphState]:
    """Track known-good states as git commits; roll back regressions and count zero-progress plateaus."""
    _recycle_sandbox_for_retry(ctx, reason=f"build retry ({step_key})")

    cur_tier, cur_neg_fail, cur_pass, cur_label = score_verification_outcome(
        output.command_evidence, output.failures, passed=False
    )
    cur_score = [cur_tier, cur_neg_fail, cur_pass]

    prev_sha = str(state.get("best_retry_tree_sha") or "").strip()
    prev_score_raw = state.get("best_retry_score") or []
    prev_score = [int(x) for x in prev_score_raw] if len(prev_score_raw) == 3 else []
    prev_label = str(state.get("best_retry_label") or "").strip()
    prev_feedback = str(state.get("best_retry_feedback") or "").strip()
    prev_step = str(state.get("best_retry_step_id") or "")
    prev_plateau = int(state.get("consecutive_plateau_retries") or 0)

    restore_fn = getattr(ctx.workspace, "restore_worktree", None)

    if (
        callable(restore_fn)
        and prev_sha
        and prev_score
        and prev_step == step_key
        and cur_score < prev_score
    ):
        restored = bool(restore_fn(ctx.handle, prev_sha))
        if restored:
            logger.warning(
                "Retry regressed verification for issue #%d (%s -> %s); "
                "rolled back worktree to known-good commit %s",
                ctx.issue.number,
                prev_label or prev_score,
                cur_label,
                prev_sha[:12],
            )
            _emit_event(
                ctx,
                "regression_rollback",
                run_id=state["run_id"],
                issue_number=ctx.issue.number,
                step_id=step_key,
                from_label=prev_label,
                to_label=cur_label,
                restored_tree_sha=prev_sha[:12],
            )
            attempt_summary = " ".join((output.summary or "").split())[:350]
            baseline_fb = prev_feedback or new_feedback
            rolled_feedback = (
                "[Regression Reverted]\n"
                f"Your previous retry regressed verification from `{prev_label}` to `{cur_label}` "
                f"and was automatically rolled back via git to known-good commit `{prev_sha[:12]}`.\n"
                + (
                    f"Reverted attempt summary (DO NOT repeat this approach): {attempt_summary}\n"
                    if attempt_summary
                    else ""
                )
                + "\nMake a narrower, surgical edit targeting ONLY the failure below:\n\n"
                + baseline_fb
            )
            return rolled_feedback, {
                "best_retry_tree_sha": prev_sha,
                "best_retry_score": prev_score,
                "best_retry_label": prev_label,
                "best_retry_feedback": baseline_fb,
                "best_retry_step_id": step_key,
                "consecutive_plateau_retries": prev_plateau,
            }

    if prev_step == step_key and prev_score and cur_score == prev_score:
        next_plateau = prev_plateau + 1
        logger.warning(
            "Local build retry plateaued for issue #%d step=%s at '%s' (%d consecutive plateau retries)",
            ctx.issue.number,
            step_key,
            cur_label,
            next_plateau,
        )
        _emit_event(
            ctx,
            "retry_plateau",
            run_id=state["run_id"],
            issue_number=ctx.issue.number,
            step_id=step_key,
            score_label=cur_label,
            consecutive_plateau_retries=next_plateau,
            max_plateau_retries=ctx.config.guardrails.max_plateau_retries_per_step,
        )
    else:
        next_plateau = 0

    commit_sha = (
        _commit_state_checkpoint(
            ctx,
            message=f"wip(retry): checkpoint state ({cur_label})",
            label=f"retry-state ({cur_label})",
        )
        if callable(restore_fn)
        else ""
    )
    ratchet_updates: FactoryGraphState = {
        "best_retry_score": cur_score,
        "best_retry_label": cur_label,
        "best_retry_feedback": new_feedback,
        "best_retry_step_id": step_key,
        "consecutive_plateau_retries": next_plateau,
    }
    if commit_sha:
        ratchet_updates["best_retry_tree_sha"] = commit_sha
    return new_feedback, ratchet_updates


def _try_push_checkpoint(ctx: PipelineContext, *, label: str) -> bool:
    """Best-effort push of a local step/WIP checkpoint commit to the remote feature branch."""
    if not ctx.config.guardrails.push_checkpoints_to_remote:
        return False
    try:
        ctx.workspace.push_branch(ctx.handle)
        logger.info(
            "Pushed %s checkpoint to origin/%s (issue #%d)",
            label,
            ctx.handle.branch_name,
            ctx.issue.number,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Could not push %s checkpoint to origin/%s (continuing locally): %s",
            label,
            ctx.handle.branch_name,
            exc,
        )
        return False


def _extract_upstream_review_feedback(prior_feedback: str) -> str:
    """Return upstream Review/Accept/Merge feedback, dropping stale local verification failures."""
    text = (prior_feedback or "").strip()
    if not text:
        return ""
    prior_marker = "## Previous Unresolved Feedback"
    if prior_marker in text:
        text = text.split(prior_marker, 1)[1].strip()
    stale_prefixes = (
        "[Build Local Verification Failed]",
        "[Test Verification Gate Failed]",
        "[Build Step ",
        "[Regression Reverted]",
    )
    if text.startswith(stale_prefixes):
        return ""
    return text


class FactoryGraphState(TypedDict, total=False):
    """JSON-serializable state persisted across LangGraph SQLite checkpoints."""

    run_id: str
    issue_number: int
    is_rework: bool
    conflicts_resolved: bool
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
    completed_build_step_ids: list[str]
    active_build_step_id: str
    last_failed_build_step_id: str
    best_retry_tree_sha: str
    best_retry_score: list[int]
    best_retry_label: str
    best_retry_feedback: str
    best_retry_step_id: str
    consecutive_plateau_retries: int
    po_output: dict[str, Any] | None
    architect_output: dict[str, Any] | None
    developer_output: dict[str, Any] | None
    qa_output: dict[str, Any] | None
    ui_verification: dict[str, Any] | None
    review_bundle: dict[str, Any] | None
    uat_output: dict[str, Any] | None
    external_uat_reason: str
    rescope_reason: str
    plan_scope_issues: list[str]
    plan_route: dict[str, Any] | None
    pre_build_route: dict[str, Any] | None
    pre_merge_route: dict[str, Any] | None
    router_rescope_model: str
    router_rescope_effort: str
    router_escape_model: str
    router_escape_effort: str
    fallback_attempts: int
    trigger_fallback_unblock: bool
    fallback_reason: str
    self_heal_recovery_active: bool
    blocked_reason: str
    missing_prerequisites: list[str]
    escalation_reason: str
    sandbox_tooling_gaps: list[dict[str, Any]]
    final_status: str
    pr_number: int | None
    pr_url: str


def _merge_sandbox_tooling_gaps(
    existing: list[dict[str, Any]] | None,
    *new_gaps: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = [g for g in (existing or []) if isinstance(g, dict)]
    seen = {
        (
            str(g.get("kind") or ""),
            str(g.get("missing_item") or "").lower(),
            bool(g.get("blocking", False)),
        )
        for g in merged
    }
    for gap in new_gaps:
        if not isinstance(gap, dict):
            continue
        key = (
            str(gap.get("kind") or ""),
            str(gap.get("missing_item") or "").lower(),
            bool(gap.get("blocking", False)),
        )
        if key not in seen:
            seen.add(key)
            merged.append(gap)
    return merged


def _extract_gaps_from_evidence(evidence: list[Any]) -> list[dict[str, Any]]:
    gaps: list[dict[str, Any]] = []
    for ev in evidence:
        gap = getattr(ev, "sandbox_tooling_gap", None)
        if isinstance(gap, dict):
            gaps.append(gap)
    return gaps


def _extract_gap_from_exception(exc: BaseException) -> dict[str, Any] | None:
    gap = getattr(exc, "sandbox_tooling_gap", None)
    if gap is None:
        return None
    dumped = gap.model_dump() if hasattr(gap, "model_dump") else dict(gap)
    dumped.setdefault("blocking", True)
    return dumped


def apply_code_review_minor_only_guard(
    output: CodeReviewOutput,
    *,
    issue_number: int,
    has_unresolved_conflicts: bool = False,
) -> bool:
    """Auto-approve Code Review verdicts that rejected solely on `minor` findings (0 critical/major).

    Preserves all reported `minor` findings for observability while preventing cosmetic nits from
    burning a full local Build rework loop. Returns True when the verdict was normalized to approve.
    """
    if has_unresolved_conflicts:
        return False
    if output.decision != "reject" or not output.findings:
        return False
    if any(f.severity in {"critical", "major"} for f in output.findings):
        return False
    if not all(f.severity == "minor" for f in output.findings):
        return False
    logger.info(
        "Code Review rejected issue #%d with %d minor-only finding(s) (0 critical/major); "
        "treating as approved to avoid minor-nit rework churn.",
        issue_number,
        len(output.findings),
    )
    output.decision = "approve"
    note = f"[Auto-approved: {len(output.findings)} minor-only finding(s), 0 critical/major]"
    output.summary = f"{note} {output.summary}".strip() if output.summary else note
    return True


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
    parent_story_context: str = ""
    on_event: Callable[[dict[str, Any]], None] | None = None
    uat_registry: UATProviderRegistry | None = None
    uat_provider: ExternalUATProvider | None = None
    rescope_registry: RescopeProviderRegistry | None = None
    rescope_provider: RescopeProvider | None = None
    frontier_registry: FrontierProviderRegistry | None = None
    adversarial_security_provider: FrontierProvider | None = None
    plan_provider: FrontierProvider | None = None
    skip_external_uat: bool = False
    uat_provider_name: str | None = None
    uat_model: str | None = None
    uat_effort: str | None = None
    uat_skill: str | None = None
    sandbox_config: ResolvedSandboxConfig | None = None
    phase_skills: dict[str, ResolvedPhaseSkill] = field(default_factory=dict)
    skill_report: RepoSkillValidationReport | None = None
    bypass_plan_cache: bool = False
    coordinator: RepoCoordinator | None = None
    in_flight_issues_provider: Callable[[], Collection[int]] | None = None
    cancel_event: threading.Event | None = None
    pause_controller: FactoryPauseController | None = None
    resume_from_checkpoint: bool = False
    resume_checkpoint: ResumeCheckpointBox | None = None
    checkpoint_saver: Callable[[str, str, dict[str, Any] | None], None] | None = None


_REWORK_CMD_LINE_RE = re.compile(
    r"Command\s+[`']([^`']+)[`'](?:\s+\[[^\]]+\])?(?:\s+\([^)]*\))?\s+failed(?:\s+with)?\s*\(?exit(?:\s+code)?\s+(-?\d+)\)?",
    re.IGNORECASE,
)
_REWORK_DIAGNOSTIC_LINE_RE = re.compile(
    r"(?:^|\b)(?:error(?:\[E\d+\])?:|FAILED\b|FAIL:|Diff in |panicked at|AssertionError|"
    r"TypeError|SyntaxError|unsafe|SAFETY_ERROR:|ERROR:|warning:)",
    re.IGNORECASE,
)
_REWORK_NOISE_PREFIXES: tuple[str, ...] = (
    "compiling ",
    "checking ",
    "finished ",
    "running ",
    "downloading ",
    "updating ",
    "blocking waiting for file lock",
)


def _truncate_word_boundary(text: str, max_chars: int = 160) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_chars:
        return clean
    clipped = clean[: max_chars - 1]
    if " " in clipped:
        clipped = clipped.rsplit(" ", 1)[0]
    return clipped.rstrip(" ,;:-") + "…"


def _summarize_rework_feedback(gate: str, feedback: str) -> str:
    """Produce a concise, actionable 1-line diagnostic headline for Live Monitor retry cards."""
    raw = (feedback or "").strip()
    if not raw:
        return f"Rejected at {gate}"

    # Strip trailing preserved upstream feedback so the retry card reflects *this* failure.
    primary = raw.split("## Previous Unresolved Feedback", 1)[0].strip() or raw
    lines = [ln.strip() for ln in primary.splitlines() if ln.strip()]

    # Special case: zero-edit rework rejection or other direct single-line build failure.
    for ln in lines:
        if "zero file modifications" in ln.lower():
            return _truncate_word_boundary(ln.lstrip("- ").strip(), 160)

    # Extract failing check name & exit code (e.g. `lint` failed (exit 1)) + first real error line.
    cmd_match = _REWORK_CMD_LINE_RE.search(primary)
    if cmd_match:
        check_name, exit_code = cmd_match.group(1), cmd_match.group(2)
        header = f"{check_name} failed (exit {exit_code})"
        # Find diagnostic lines inside the command output block (after `Command `...` failed ...:`).
        diag_line = ""
        cmd_block_idx = -1
        for idx, ln in enumerate(lines):
            if ln.startswith("Command `") and "failed" in ln:
                cmd_block_idx = idx
                break
        output_lines = lines[cmd_block_idx + 1 :] if cmd_block_idx >= 0 else []
        for ln in output_lines:
            if _REWORK_DIAGNOSTIC_LINE_RE.search(ln):
                diag_line = ln
                break
        if not diag_line:
            for ln in output_lines:
                if not ln.lower().startswith(_REWORK_NOISE_PREFIXES):
                    diag_line = ln
                    break
        if diag_line:
            return _truncate_word_boundary(f"{header} — {diag_line}", 165)
        return header

    # Review / Accept / QA narrative feedback: drop leading `[role Rejected]` wrapper.
    cleaned = re.sub(r"^\[[^\]]+\]\s*", "", primary).strip()
    first_para = next((ln.strip() for ln in cleaned.splitlines() if ln.strip()), cleaned)
    return _truncate_word_boundary(first_para, 165)


def _classify_rework_comment_source(raw: str) -> str:
    """Classify the source of a PR/issue rework comment for plain-English iteration summaries."""
    text = raw or ""
    lower = text.lower()
    if "local auto-merge blocked" in lower and ("ci failed" in lower or "github ci check" in lower):
        return "ci_failed"
    if (
        "<!-- vibefab-external-uat -->" in text
        or "<!-- vibefab-uat-rejected -->" in text
        or "<!-- factory-external-uat -->" in text
        or "<!-- factory-uat-rejected -->" in text
        or "### external uat verdict" in lower
        or "### local auto-merge blocked" in lower
    ):
        return "merge_gate"
    if "<!-- vibefab-parent-accept -->" in text or "vibefab parent acceptance" in lower:
        return "parent_acceptance"
    return "human_review" if text.strip() else ""


def _extract_rework_context_with_source(
    issue: GitHubIssue,
    existing_pr: PullRequestInfo | None,
) -> tuple[str, str, str]:
    """Return `(plain_english_summary, full_detail, rework_source)` from the latest PR/issue comment.

    Ignores VibeFab's own automated status progress comments so the Live Monitor shows the actual
    Merge Gate / CI / human reviewer reason explaining why this rework is running and what needs to change.
    """
    candidates: list[str] = []
    if existing_pr is not None:
        for comment in reversed(existing_pr.comments):
            body = (comment.body or "").strip()
            if body and not any(m in body for m in STATUS_COMMENT_MARKERS):
                candidates.append(body)
                break
    if not candidates:
        for comment in reversed(issue.comments):
            body = (comment.body or "").strip()
            if body and not any(m in body for m in STATUS_COMMENT_MARKERS):
                candidates.append(body)
                break
    if not candidates:
        return "", "", ""

    raw = candidates[0]
    source = _classify_rework_comment_source(raw)
    cleaned_detail = re.sub(r"<!--.*?-->", "", raw, flags=re.DOTALL).strip()
    if not cleaned_detail:
        return "", "", source

    # Prefer the structured Merge Gate `#### Summary` paragraph if present.
    summary_match = re.search(
        r"####\s+Summary\s*\n+([^\n#][^\n]*(?:\n(?![#\-\*])[^\n]+)*)",
        cleaned_detail,
        re.IGNORECASE,
    )
    if summary_match:
        summary_text = _truncate_word_boundary(summary_match.group(1), 240)
    else:
        non_heading = [
            ln.strip()
            for ln in cleaned_detail.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        summary_text = _truncate_word_boundary(
            non_heading[0] if non_heading else cleaned_detail, 240
        )

    return summary_text, cleaned_detail[:3500], source


def _extract_rework_context(
    issue: GitHubIssue,
    existing_pr: PullRequestInfo | None,
) -> tuple[str, str]:
    """Return `(plain_english_summary, full_detail)` from the latest PR/issue review comment."""
    summary_text, detail_text, _ = _extract_rework_context_with_source(issue, existing_pr)
    return summary_text, detail_text


def _format_plain_fallback_reason(
    pre_build: PreBuildRouteDecision,
    *,
    is_rework: bool,
    prior_failed_local_runs: int = 0,
    prior_merge_rejections: int = 0,
) -> str:
    """Produce a plain-English explanation of why Frontier assist stepped in before local Build."""
    files_note = (
        f"{pre_build.planned_files} file(s)" if pre_build.planned_files > 0 else "this task"
    )
    if is_rework and prior_merge_rejections >= 1:
        round_word = "time" if prior_merge_rejections == 1 else "times"
        return (
            f"Merge gate requested changes {prior_merge_rejections} {round_word} on earlier local "
            f"builds, so Frontier assist is stepping in to resolve the remaining findings cleanly."
        )
    if prior_failed_local_runs >= 1:
        return (
            f"Local AI struggled on this task in {prior_failed_local_runs} earlier attempt(s), so Frontier "
            f"assist is stepping in to finish the remaining {files_note} cleanly."
        )
    if is_rework:
        return (
            f"Routing this high-risk rework ({files_note}) directly to Frontier assist to "
            "close out the requested changes cleanly."
        )
    return (
        f"This task ({files_note}, {pre_build.risk_level} risk) exceeded local build limits "
        "and couldn't be split further, so Frontier assist is stepping in directly."
    )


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
        "### VibeFab Status",
        f"- **State:** `{status.value}`",
        f"- **Phase:** `{stage}`",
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
    provenance: dict[str, Any] | None = None,
) -> str:
    """Build the structured PR description for the Merge gate."""
    lines = [f"Closes #{issue.number}"]

    protected_hits = review_bundle.routing.protected_paths_hit if review_bundle else []
    if protected_hits:
        joined = ", ".join(f"`{p}`" for p in protected_hits)
        lines.extend(
            [
                "",
                "> [!WARNING]",
                f"> **Protected Path Modified:** This PR modifies sensitive path(s): {joined}. "
                "Security review was automatically enforced; please inspect carefully before merge.",
            ]
        )

    lines.extend(
        [
            "",
            "## Summary",
            developer.summary if (developer and developer.summary) else issue.title,
        ]
    )

    if provenance is not None:
        local_models = [str(m) for m in (provenance.get("local_models") or []) if m]
        frontier_models = [str(m) for m in (provenance.get("frontier_models") or []) if m]
        local_model_str = ", ".join(f"`{m}`" for m in local_models) if local_models else "`local`"
        frontier_model_str = (
            ", ".join(f"`{m}`" for m in frontier_models) if frontier_models else "`frontier`"
        )
        used_fallback = bool(provenance.get("used_fallback_unblock"))
        used_adv_sec = bool(provenance.get("used_adversarial_security"))
        used_frontier_plan = bool(provenance.get("used_frontier_plan"))
        local_calls = int(provenance.get("local_calls") or 0)
        frontier_calls = int(provenance.get("frontier_calls") or 0)
        local_uncached = int(provenance.get("local_uncached_tokens") or 0)
        frontier_uncached = int(provenance.get("frontier_uncached_tokens") or 0)

        frontier_stages: list[str] = []
        if used_frontier_plan:
            frontier_stages.append("Frontier Plan")
        if used_fallback:
            frontier_stages.append("Fallback Unblock")
        if used_adv_sec:
            frontier_stages.append("Frontier Adversarial Security")
        if frontier_stages:
            impl_summary = (
                f"Local ({local_model_str}) + {' + '.join(frontier_stages)} ({frontier_model_str})"
            )
        else:
            impl_summary = f"100% Local ({local_model_str})"

        lines.extend(
            [
                "",
                "## Execution Provenance",
                "| Field | Details |",
                "| --- | --- |",
                f"| **Implementation** | {impl_summary} |",
                f"| **Local vs. Frontier** | Local: `{local_uncached:,}` uncached tokens ({local_calls} calls) · Frontier: `{frontier_uncached:,}` uncached tokens ({frontier_calls} calls) |",
            ]
        )

    lines.extend(
        [
            "",
            "## Plan",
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

    lines.extend(["", "## Test Verification"])
    if qa:
        lines.append(f"- **Decision:** `{qa.decision}`")
        if qa.summary:
            lines.append(f"- **Summary:** {qa.summary}")
        for ev in qa.command_evidence:
            badge = "PASS" if ev.passed else "FAIL"
            warn_suffix = (
                f" — ⚠️ {len(ev.hygiene_warnings)} hygiene warning(s)"
                if ev.hygiene_warnings
                else ""
            )
            lines.append(
                f"- `{ev.name}` (`{ev.command}`): **{badge}** (exit {ev.exit_code}, {ev.duration_seconds}s){warn_suffix}"
            )
        hygiene_block = format_hygiene_warnings_block(qa.command_evidence)
        if hygiene_block:
            lines.extend(["", "> [!WARNING]", *[f"> {ln}" for ln in hygiene_block.splitlines()]])
        if qa.integrity_report is not None:
            lines.append(format_integrity_report_markdown(qa.integrity_report))
        if qa.ui_verification is not None and qa.ui_verification.executed:
            lines.extend(["", "### Headless UI Verification", format_ui_verification_summary(qa.ui_verification)])
    else:
        lines.append("- _(no Test evidence recorded)_")

    lines.extend(["", "## Review (Fresh Context)"])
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
        lines.append("- _(no review findings recorded)_")

    lines.extend(["", "## Accept Checklist"])
    if uat:
        lines.append(f"- **Decision:** `{uat.decision}` (rework cycles: `{rework_cycles}`)")
        if uat.summary:
            lines.append(f"- **Summary:** {uat.summary}")
        for item in uat.criteria_results:
            box = "x" if item.passed else " "
            ev_text = f" — {item.evidence}" if item.evidence else ""
            lines.append(f"- [{box}] {item.criterion}{ev_text}")
    else:
        lines.append("- _(no acceptance checklist recorded)_")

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
    extra_event_fields: dict[str, Any] = {}
    if role == RoleName.PLAN and isinstance(structured_output, dict):
        planned_files: list[str] = []
        raw_files = structured_output.get("files_to_modify")
        if isinstance(raw_files, list):
            planned_files.extend(str(f) for f in raw_files if isinstance(f, str) and f.strip())
        raw_steps = structured_output.get("build_steps")
        if isinstance(raw_steps, list):
            for step_obj in raw_steps:
                if isinstance(step_obj, dict):
                    step_files = step_obj.get("files_to_modify")
                    if isinstance(step_files, list):
                        planned_files.extend(
                            str(f) for f in step_files if isinstance(f, str) and f.strip()
                        )
        if planned_files:
            extra_event_fields["files_to_modify"] = list(dict.fromkeys(planned_files))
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
        **extra_event_fields,
    )


def _build_graph(ctx: PipelineContext) -> StateGraph:
    graph: StateGraph = StateGraph(FactoryGraphState)

    def _inline_merge_gate_enabled() -> bool:
        if ctx.skip_external_uat or not ctx.config.external_uat.run_inline:
            return False
        if ctx.target_config.uat.enabled is not None:
            return ctx.target_config.uat.enabled
        return ctx.config.external_uat.enabled

    def node_spec(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        logger.info("=== Phase %d: Spec (issue #%d) ===", step, ctx.issue.number)
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="spec",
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
                phase_skill=ctx.phase_skills.get("spec"),
            )
            _record_role_step(
                ctx,
                run_id=state["run_id"],
                role=RoleName.SPEC,
                model=ctx.config.role_config(RoleName.SPEC).model,
                iteration=step,
                decision=output.decision,
                usage=usage,
                transcript=transcript,
                structured_output=output.model_dump(),
                rework_cycles=state.get("rework_cycles", 0),
                summary=output.summary or output.blocked_reason,
            )
            logger.info(
                "=== Spec done: decision=%s (tokens=%d) ===",
                output.decision,
                usage.total_tokens,
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "spec",
                "po_output": output.model_dump(),
            }
            if output.decision == "blocked":
                updates["blocked_reason"] = output.blocked_reason or "Blocked in Spec phase"
                updates["missing_prerequisites"] = output.missing_prerequisites
            elif output.decision == "needs_rescope":
                updates["rescope_reason"] = (
                    output.blocked_reason
                    or ("; ".join(output.scope_issues) if output.scope_issues else "")
                    or "Rejected by Product Owner Scope Check: issue is too broad for a single PR."
                )
            return updates
        except (RunCancelledError, RunSuspendedError):
            raise
        except BudgetExceededError as exc:
            return {
                "step_counter": step,
                "current_stage": "spec",
                "escalation_reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "spec",
                "escalation_reason": f"Spec phase failed: {exc}",
            }

    def node_resolve_conflicts(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0)
        rework_cycles = state.get("rework_cycles", 0)
        if ctx.handle.conflict_info is None:
            return {"step_counter": step}

        live_conflict = refresh_live_conflict_info(
            ctx.workspace, ctx.handle, ctx.handle.conflict_info
        )
        if live_conflict is None:
            cleared = _clear_resolved_conflicts_if_clean(
                ctx,
                run_id=state["run_id"],
                stage="resolve_conflicts",
            )
            return {
                "step_counter": step,
                "conflicts_resolved": bool(state.get("conflicts_resolved") or cleared),
            }

        ctx.handle.conflict_info = live_conflict
        router_cfg = ctx.config.router
        is_heavy = is_heavy_merge_conflict(live_conflict, router_cfg)
        can_frontier_assist = bool(
            router_cfg.conflict_frontier_assist_enabled and ctx.config.fallback.enabled
        )
        changed_before = ctx.workspace.get_changed_files(ctx.handle)
        initial_conflict_paths = [cf.path for cf in live_conflict.conflicting_files]

        tier2_reason = ""
        if not is_heavy and router_cfg.conflict_local_max_retries > 0:
            max_local = router_cfg.conflict_local_max_retries
            logger.info(
                "=== ResolveConflicts (Tier 1 Local): issue #%d (%d file(s), %d hunk(s), max_retries=%d) ===",
                ctx.issue.number,
                live_conflict.file_count,
                live_conflict.total_hunks,
                max_local,
            )
            _emit_event(
                ctx,
                "conflict_resolution_started",
                run_id=state["run_id"],
                issue_number=ctx.issue.number,
                tier=1,
                file_count=live_conflict.file_count,
                total_hunks=live_conflict.total_hunks,
                total_conflict_lines=live_conflict.total_conflict_lines,
                files=list(initial_conflict_paths),
            )
            prior_feedback = ""
            prev_sig: tuple[tuple[str, ...], int, str] | None = None
            attempts_run = 0

            for attempt in range(1, max_local + 1):
                attempts_run = attempt
                step += 1
                _update_issue_status(
                    ctx,
                    run_id=state["run_id"],
                    stage="build",
                    status=StatusLabel.IN_PROGRESS,
                    rework_cycles=rework_cycles,
                    detail=(
                        f"Resolving merge conflicts locally (Tier 1 attempt {attempt}/{max_local}: "
                        f"{live_conflict.file_count} file(s), {live_conflict.total_hunks} hunk(s))..."
                    ),
                )
                try:
                    out, transcript, usage, unresolved = run_local_conflict_resolver(
                        gateway=ctx.gateway,
                        config=ctx.config,
                        workspace=ctx.workspace,
                        handle=ctx.handle,
                        target_config=ctx.target_config,
                        issue=ctx.issue,
                        conflict_info=live_conflict,
                        budget=ctx.budget,
                        attempt=attempt,
                        max_attempts=max_local,
                        changed_before=changed_before,
                        prior_feedback=prior_feedback,
                        repo_instructions=ctx.repo_instructions,
                        on_event=_role_event_forwarder(ctx, state["run_id"]),
                    )
                except (RunCancelledError, RunSuspendedError):
                    raise
                except StructuredOutputParseError as parse_exc:
                    unresolved = ctx.workspace.find_unresolved_conflicts(ctx.handle)
                    out = DeveloperOutput(
                        summary=(
                            "Local conflict resolution failed to emit valid JSON; retrying."
                        ),
                        files_changed=sorted(ctx.workspace.get_changed_files(ctx.handle)),
                        conflicts_resolved=len(unresolved) == 0,
                        local_checks_passed=False,
                        failures=[f"Structured output parse failed: {parse_exc}"],
                    )
                    transcript = []
                    usage = TokenUsage()
                except (BudgetExceededError, EnvironmentToolchainError) as exc:
                    return {
                        "step_counter": step,
                        "current_stage": "build",
                        "escalation_reason": str(exc),
                        "sandbox_tooling_gaps": _merge_sandbox_tooling_gaps(
                            state.get("sandbox_tooling_gaps"),
                            _extract_gap_from_exception(exc),
                        ),
                    }
                except Exception as exc:  # noqa: BLE001
                    return {
                        "step_counter": step,
                        "current_stage": "build",
                        "escalation_reason": f"Local merge conflict resolution failed: {exc}",
                    }

                violated = find_unauthorized_protected_changes(
                    changed_before=changed_before,
                    changed_after=ctx.workspace.get_changed_files(ctx.handle),
                    conflicting_paths=initial_conflict_paths,
                    issue=ctx.issue,
                    target_config=ctx.target_config,
                )
                if violated:
                    out.local_checks_passed = False
                    out.failures.append(
                        f"Unauthorized modification to protected/frozen path(s): {', '.join(violated)}"
                    )

                _record_role_step(
                    ctx,
                    run_id=state["run_id"],
                    role=RoleName.BUILD,
                    model=ctx.config.role_config(RoleName.BUILD).model,
                    iteration=step,
                    decision="completed" if (out.local_checks_passed and not unresolved) else "fail",
                    usage=usage,
                    transcript=transcript,
                    structured_output={
                        **out.model_dump(),
                        "conflict_resolution": True,
                        "conflict_tier": 1,
                        "attempt": attempt,
                    },
                    rework_cycles=rework_cycles,
                    summary=(
                        f"[Conflict Sync Tier 1 {attempt}/{max_local}] "
                        f"{out.summary or ('resolved conflicts' if out.local_checks_passed else 'conflicts remain')}"
                    ),
                )

                if violated:
                    return {
                        "step_counter": step,
                        "current_stage": "build",
                        "escalation_reason": (
                            "Local merge conflict resolution modified protected/frozen path(s) "
                            f"without authorization: {', '.join(violated)}"
                        ),
                    }

                if out.local_checks_passed and not unresolved:
                    _clear_resolved_conflicts_if_clean(
                        ctx,
                        run_id=state["run_id"],
                        stage="resolve_conflicts",
                    )
                    _emit_event(
                        ctx,
                        "conflict_resolution_completed",
                        run_id=state["run_id"],
                        issue_number=ctx.issue.number,
                        tier=1,
                        resolved=True,
                        attempts=attempt,
                    )
                    logger.info(
                        "=== ResolveConflicts (Tier 1 Local) PASSED for issue #%d on attempt %d/%d ===",
                        ctx.issue.number,
                        attempt,
                        max_local,
                    )
                    return {
                        "step_counter": step,
                        "current_stage": "build",
                        "conflicts_resolved": True,
                    }

                refreshed_conflict = refresh_live_conflict_info(
                    ctx.workspace, ctx.handle, live_conflict
                )
                fail_fp = compute_failure_fingerprint(
                    "conflict_resolution",
                    out.failures,
                    "; ".join(out.failures),
                    worktree_root=ctx.handle.worktree_path,
                )
                cur_sig = (
                    tuple(unresolved),
                    refreshed_conflict.total_hunks if refreshed_conflict is not None else 0,
                    fail_fp,
                )
                if prev_sig is not None and cur_sig == prev_sig:
                    logger.warning(
                        "Tier-1 local conflict resolution plateaued on attempt %d/%d for issue #%d; "
                        "stopping local retries early.",
                        attempt,
                        max_local,
                        ctx.issue.number,
                    )
                    if refreshed_conflict is not None:
                        live_conflict = refreshed_conflict
                    break
                prev_sig = cur_sig
                prior_feedback = format_verification_failures(
                    header=f"Local Conflict Resolution Attempt {attempt}/{max_local} Failed",
                    summary="Remaining merge conflict markers or compilation failures:",
                    failures=out.failures,
                    evidence=out.command_evidence,
                )
                if refreshed_conflict is not None:
                    live_conflict = refreshed_conflict
                    ctx.handle.conflict_info = refreshed_conflict
                else:
                    # All conflict markers are gone; only a compile error remains for next attempt.
                    live_conflict = live_conflict.model_copy(update={"conflicting_files": []})

            # Tier 1 exhausted or plateaued.
            remaining_after_t1 = refresh_live_conflict_info(
                ctx.workspace, ctx.handle, ctx.handle.conflict_info
            )
            if remaining_after_t1 is None:
                # All markers were removed, only compilation failed. Clear stale conflict_info
                # before escalating to Tier 2 or handing off to Plan -> Build.
                _clear_resolved_conflicts_if_clean(
                    ctx,
                    run_id=state["run_id"],
                    stage="resolve_conflicts",
                )
                if not can_frontier_assist:
                    return {
                        "step_counter": step,
                        "current_stage": "build",
                        "conflicts_resolved": True,
                    }
                tier2_reason = (
                    f"Local Tier-1 conflict resolution cleared markers in {attempts_run} attempt(s) "
                    "but branch compilation checks still failed."
                )
                # Keep live_conflict metadata for Tier 2 prompt context (0 markers, compile fix).
            else:
                ctx.handle.conflict_info = remaining_after_t1
                live_conflict = remaining_after_t1
                tier2_reason = (
                    f"Local Tier-1 conflict resolution failed/plateaued after {attempts_run} attempt(s) "
                    f"with {remaining_after_t1.file_count} file(s) and "
                    f"{remaining_after_t1.total_hunks} hunk(s) still unresolved."
                )
        else:
            tier2_reason = (
                f"Heavy semantic merge conflicts ({live_conflict.file_count} file(s), "
                f"{live_conflict.total_hunks} hunk(s)) exceed local Tier-1 thresholds "
                f"({router_cfg.conflict_local_max_files} files / {router_cfg.conflict_local_max_hunks} hunks)."
            )

        # Tier 2: Scoped Frontier conflict resolution (only if enabled).
        if not can_frontier_assist:
            logger.info(
                "=== ResolveConflicts: Frontier conflict assist disabled for issue #%d; "
                "continuing to Plan with active conflict_info ===",
                ctx.issue.number,
            )
            return {
                "step_counter": step,
                "conflicts_resolved": bool(
                    state.get("conflicts_resolved") or ctx.handle.conflict_info is None
                ),
            }

        step += 1
        fallback_cfg = ctx.config.fallback
        logger.info(
            "=== Phase %d: ResolveConflicts (Tier 2 Scoped Frontier) issue #%d via %s/%s (%s) ===",
            step,
            ctx.issue.number,
            fallback_cfg.provider,
            fallback_cfg.model,
            tier2_reason,
        )
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="fallback_unblock",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=rework_cycles,
            detail=(
                f"Resolving heavy merge conflicts via scoped Frontier assist "
                f"(`{fallback_cfg.provider}/{fallback_cfg.model}`)..."
            ),
        )
        _emit_event(
            ctx,
            "conflict_resolution_started",
            run_id=state["run_id"],
            issue_number=ctx.issue.number,
            tier=2,
            provider=fallback_cfg.provider,
            model=fallback_cfg.model,
            file_count=live_conflict.file_count,
            total_hunks=live_conflict.total_hunks,
            reason=tier2_reason,
        )
        try:
            result = run_frontier_conflict_resolve(
                config=fallback_cfg,
                issue=ctx.issue,
                handle=ctx.handle,
                conflict_info=live_conflict,
                target_config=ctx.target_config,
                escalation_reason=tier2_reason,
                repo_instructions=ctx.repo_instructions,
                on_event=_role_event_forwarder(ctx, state["run_id"]),
            )
        except FallbackUnblockError as exc:
            logger.error(
                "Scoped Frontier conflict resolution failed for issue #%d: %s",
                ctx.issue.number,
                exc,
            )
            return {
                "step_counter": step,
                "current_stage": "fallback_unblock",
                "escalation_reason": (
                    f"{tier2_reason}\n\n"
                    f"Scoped Frontier conflict resolution ({fallback_cfg.provider}/{fallback_cfg.model}) "
                    f"failed: {exc}"
                ),
            }

        ctx.budget.record(result.usage, enforce=False)
        timeout = min(
            ctx.config.guardrails.command_timeout_seconds,
            ctx.target_config.timeouts.command_seconds,
        )
        try:
            evidence, failures, unresolved, compile_passed = run_conflict_compile_checks(
                workspace=ctx.workspace,
                handle=ctx.handle,
                target_config=ctx.target_config,
                resolved_paths=initial_conflict_paths,
                timeout=timeout,
                on_event=_role_event_forwarder(ctx, state["run_id"]),
            )
        except EnvironmentToolchainError as exc:
            return {
                "step_counter": step,
                "current_stage": "fallback_unblock",
                "escalation_reason": str(exc),
                "sandbox_tooling_gaps": _merge_sandbox_tooling_gaps(
                    state.get("sandbox_tooling_gaps"),
                    _extract_gap_from_exception(exc),
                ),
            }

        changed_after = ctx.workspace.get_changed_files(ctx.handle)
        violated = find_unauthorized_protected_changes(
            changed_before=changed_before,
            changed_after=changed_after,
            conflicting_paths=initial_conflict_paths,
            issue=ctx.issue,
            target_config=ctx.target_config,
        )
        if violated:
            failures.append(
                f"Unauthorized modification to protected/frozen path(s): {', '.join(violated)}"
            )

        tier2_ok = not unresolved and not violated and compile_passed
        dev_out = DeveloperOutput(
            summary=f"[Conflict Sync via {result.provider}/{result.model}] {result.summary}",
            files_changed=changed_after,
            conflicts_resolved=len(unresolved) == 0,
            local_checks_passed=tier2_ok,
            command_evidence=evidence,
            failures=failures,
            notes=f"Scoped conflict resolution duration: {result.duration_seconds}s",
        )
        _record_role_step(
            ctx,
            run_id=state["run_id"],
            role=RoleName.FALLBACK_UNBLOCK,
            model=f"{result.provider}/{result.model} ({result.effort})",
            iteration=step,
            decision="completed" if (not unresolved and not violated) else "fail",
            usage=result.usage,
            transcript=[],
            structured_output={
                **dev_out.model_dump(),
                "purpose": "conflict_resolve",
                "conflict_resolution": True,
                "conflict_tier": 2,
            },
            rework_cycles=rework_cycles,
            summary=dev_out.summary,
        )

        if violated:
            return {
                "step_counter": step,
                "current_stage": "fallback_unblock",
                "escalation_reason": (
                    "Scoped Frontier conflict resolution modified protected/frozen path(s) "
                    f"without authorization: {', '.join(violated)}"
                ),
            }
        if unresolved:
            return {
                "step_counter": step,
                "current_stage": "fallback_unblock",
                "escalation_reason": (
                    "Scoped Frontier conflict resolution left unresolved merge conflict markers in: "
                    f"{', '.join(unresolved)}"
                ),
            }

        # Zero conflict markers and zero unauthorized protected changes -> commit wip(merge-sync),
        # push checkpoint, clear conflict_info, and hand control back to local Plan -> Build!
        _clear_resolved_conflicts_if_clean(
            ctx,
            run_id=state["run_id"],
            stage="resolve_conflicts",
        )
        _emit_event(
            ctx,
            "conflict_resolution_completed",
            run_id=state["run_id"],
            issue_number=ctx.issue.number,
            tier=2,
            resolved=True,
            compile_passed=compile_passed,
            provider=result.provider,
            model=result.model,
        )
        logger.info(
            "=== ResolveConflicts (Tier 2 Scoped Frontier) DONE for issue #%d "
            "(compile_passed=%s, %.1fs) — handing back to local Plan/Build ===",
            ctx.issue.number,
            compile_passed,
            result.duration_seconds,
        )
        return {
            "step_counter": step,
            "current_stage": "fallback_unblock",
            "conflicts_resolved": True,
        }

    def node_plan(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        logger.info("=== Phase %d: Plan (issue #%d) ===", step, ctx.issue.number)
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="plan",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=state.get("rework_cycles", 0),
        )
        po_out = (
            ProductOwnerOutput.model_validate(state["po_output"])
            if state.get("po_output")
            else None
        )
        is_rework_run = bool(state.get("is_rework", False))
        try:
            prior_failed, prior_cap = ctx.audit.get_issue_local_failure_stats(
                ctx.issue.number,
                target_repo=ctx.config.target_repo,
            )
            prior_merge_rejections = (
                count_prior_uat_rejections(ctx.issue, ctx.existing_pr)
                if is_rework_run
                else 0
            )
            plan_route = evaluate_plan_route(
                config=ctx.config,
                target_config=ctx.target_config,
                issue=ctx.issue,
                metadata=ctx.metadata,
                po_output=po_out,
                is_rework=is_rework_run,
                prior_failed_local_runs=prior_failed,
                prior_local_cap_exhausted=prior_cap,
                prior_merge_rejections=prior_merge_rejections,
                conflict_info=ctx.handle.conflict_info,
            )
            logger.info(
                "=== Plan Router: route=%s tier=%s risk=%s (%s) ===",
                plan_route.route,
                plan_route.frontier_tier,
                plan_route.risk_level,
                "; ".join(plan_route.reasons[:2]),
            )
            try:
                ctx.audit.save_router_decisions(
                    state["run_id"],
                    RunRouterDecisions(plan=plan_route),
                )
            except Exception as save_exc:  # noqa: BLE001
                logger.debug("Could not persist plan router decision: %s", save_exc)
            _emit_event(
                ctx,
                "router_decision",
                run_id=state["run_id"],
                issue_number=ctx.issue.number,
                phase="plan",
                decision=plan_route.model_dump(),
            )

            plan_model_label = ctx.config.role_config(RoleName.PLAN).model
            ran_frontier_plan = False
            reused_cached_plan = False
            plan_fingerprint = compute_plan_input_fingerprint(
                target_repo=ctx.config.target_repo,
                issue=ctx.issue,
                existing_pr=ctx.existing_pr,
                conflict_info=ctx.handle.conflict_info,
                is_rework=is_rework_run,
                base_branch_sha=resolve_base_branch_sha(
                    ctx.handle.worktree_path, ctx.handle.base_branch
                ),
                target_config=ctx.target_config,
                repo_instructions_source=ctx.repo_instructions_source,
                repo_instructions=ctx.repo_instructions,
                phase_skill=ctx.phase_skills.get("plan"),
            )
            if ctx.config.router.cache_plans and not ctx.bypass_plan_cache:
                cached = load_cached_plan(
                    ctx.config.plan_cache_dir,
                    target_repo=ctx.config.target_repo,
                    issue_number=ctx.issue.number,
                    expected_fingerprint=plan_fingerprint,
                )
                if cached is not None:
                    reused_cached_plan = True
                    output = cached.architect_output
                    transcript: list[dict[str, Any]] = []
                    usage = TokenUsage()
                    plan_model_label = "deterministic-cached-plan"
                    plan_route = plan_route.model_copy(
                        update={
                            "route": "local_plan",
                            "frontier_tier": "none",
                            "resolved_model": "",
                            "resolved_effort": "",
                            "reasons": [
                                f"Reused persisted Plan from run {cached.source_run_id} "
                                "(unchanged inputs; 0 tokens)",
                            ],
                        }
                    )
                    try:
                        ctx.audit.save_router_decisions(
                            state["run_id"],
                            RunRouterDecisions(plan=plan_route),
                        )
                    except Exception as save_exc:  # noqa: BLE001
                        logger.debug("Could not persist cached plan router decision: %s", save_exc)
                    _emit_event(
                        ctx,
                        "router_decision",
                        run_id=state["run_id"],
                        issue_number=ctx.issue.number,
                        phase="plan",
                        decision=plan_route.model_dump(),
                    )
                    _emit_event(
                        ctx,
                        "plan_cache_hit",
                        run_id=state["run_id"],
                        issue_number=ctx.issue.number,
                        source_run_id=cached.source_run_id,
                        source_model=cached.source_model,
                        fingerprint=plan_fingerprint[:12],
                    )
                    logger.info(
                        "=== Plan reused from cache (0 tokens; source=%s, files=%d, fp=%s) ===",
                        cached.source_run_id,
                        len(output.files_to_modify),
                        plan_fingerprint[:12],
                    )

            if not reused_cached_plan and plan_route.route == "frontier_plan":
                try:
                    output, transcript, usage, plan_model_label = run_frontier_architect(
                        config=ctx.config,
                        workspace=ctx.workspace,
                        handle=ctx.handle,
                        target_config=ctx.target_config,
                        issue=ctx.issue,
                        metadata=ctx.metadata,
                        po_output=po_out,
                        existing_pr=ctx.existing_pr,
                        conflict_info=ctx.handle.conflict_info,
                        is_rework=is_rework_run,
                        model_override=plan_route.resolved_model,
                        effort_override=plan_route.resolved_effort,
                        repo_instructions_source=ctx.repo_instructions_source,
                        repo_instructions=ctx.repo_instructions,
                        parent_story_context=ctx.parent_story_context,
                        phase_skill=ctx.phase_skills.get("plan"),
                        frontier_registry=ctx.frontier_registry,
                        provider_override=ctx.plan_provider,
                        on_event=_role_event_forwarder(ctx, state["run_id"]),
                    )
                    ctx.budget.record(usage)
                    ran_frontier_plan = True
                except (BudgetExceededError, RunCancelledError, RunSuspendedError):
                    raise
                except Exception as fp_exc:  # noqa: BLE001
                    logger.warning(
                        "Frontier Plan (%s/%s) failed for issue #%d (%s) — falling back gracefully to local Plan.",
                        plan_route.resolved_model or "frontier",
                        plan_route.resolved_effort or "default",
                        ctx.issue.number,
                        fp_exc,
                    )
                    _emit_event(
                        ctx,
                        "frontier_plan_fallback",
                        run_id=state["run_id"],
                        issue_number=ctx.issue.number,
                        model=plan_route.resolved_model,
                        effort=plan_route.resolved_effort,
                        error=str(fp_exc)[:300],
                    )
                    plan_route = plan_route.model_copy(
                        update={
                            "route": "local_plan",
                            "frontier_tier": "none",
                            "resolved_model": "",
                            "resolved_effort": "",
                            "reasons": [
                                *plan_route.reasons,
                                f"Frontier Plan failed ({str(fp_exc)[:160]}); fell back gracefully to local Plan",
                            ],
                        }
                    )
                    try:
                        ctx.audit.save_router_decisions(
                            state["run_id"],
                            RunRouterDecisions(plan=plan_route),
                        )
                    except Exception as save_exc:  # noqa: BLE001
                        logger.debug("Could not persist fallback plan router decision: %s", save_exc)
                    _emit_event(
                        ctx,
                        "router_decision",
                        run_id=state["run_id"],
                        issue_number=ctx.issue.number,
                        phase="plan",
                        decision=plan_route.model_dump(),
                    )
                    plan_model_label = ctx.config.role_config(RoleName.PLAN).model

            if not reused_cached_plan and not ran_frontier_plan:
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
                    is_rework=is_rework_run,
                    budget=ctx.budget,
                    repo_instructions_source=ctx.repo_instructions_source,
                    repo_instructions=ctx.repo_instructions,
                    parent_story_context=ctx.parent_story_context,
                    on_event=_role_event_forwarder(ctx, state["run_id"]),
                    phase_skill=ctx.phase_skills.get("plan"),
                )
            if (
                not reused_cached_plan
                and ctx.config.router.cache_plans
                and output.decision == "proceed"
            ):
                try:
                    save_cached_plan(
                        ctx.config.plan_cache_dir,
                        target_repo=ctx.config.target_repo,
                        issue_number=ctx.issue.number,
                        fingerprint=plan_fingerprint,
                        source_run_id=state["run_id"],
                        source_model=plan_model_label,
                        source_route="frontier_plan" if ran_frontier_plan else "local_plan",
                        architect_output=output,
                    )
                except Exception as cache_exc:  # noqa: BLE001
                    logger.debug("Could not persist plan cache artifact: %s", cache_exc)
            plan_summary_text = output.plan_summary or output.blocked_reason
            if reused_cached_plan:
                plan_summary_text = f"[Cached Plan] {plan_summary_text}"
            _record_role_step(
                ctx,
                run_id=state["run_id"],
                role=RoleName.PLAN,
                model=plan_model_label,
                iteration=step,
                decision=output.decision,
                usage=usage,
                transcript=transcript,
                structured_output=output.model_dump(),
                rework_cycles=state.get("rework_cycles", 0),
                summary=plan_summary_text,
            )
            logger.info(
                "=== Plan done: mode=%s decision=%s files=%d (tokens=%d) ===",
                (
                    "cached_plan"
                    if reused_cached_plan
                    else ("frontier_plan" if ran_frontier_plan else "local_plan")
                ),
                output.decision,
                len(output.files_to_modify),
                usage.total_tokens,
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "plan",
                "architect_output": output.model_dump(),
                "plan_route": plan_route.model_dump(),
            }
            if output.decision == "blocked":
                updates["blocked_reason"] = output.blocked_reason or "Blocked in Plan phase"
                updates["missing_prerequisites"] = output.missing_prerequisites
            elif output.decision == "needs_rescope":
                plan_issues = list(output.scope_issues)
                if not plan_issues:
                    fallback_issue = (
                        output.blocked_reason
                        or output.plan_summary
                        or "Plan determined this issue spans multiple crates/subsystems and must be rescoped."
                    )
                    plan_issues = [fallback_issue]
                updates["plan_scope_issues"] = plan_issues
                updates["rescope_reason"] = (
                    output.blocked_reason
                    or "; ".join(plan_issues)
                    or "Rejected by Plan Scope Check: issue needs decomposition into child stories."
                )
            elif ctx.config.router.enabled:
                split_depth = compute_split_depth(ctx.issue, ctx.metadata, github=ctx.github)
                frontier_builds_today = ctx.audit.count_frontier_build_escapes_since(
                    hours=24,
                    target_repo=ctx.config.target_repo,
                )
                pre_build = evaluate_pre_build_route(
                    config=ctx.config,
                    target_config=ctx.target_config,
                    issue=ctx.issue,
                    metadata=ctx.metadata,
                    architect_output=output,
                    is_rework=is_rework_run,
                    split_depth=split_depth,
                    prior_failed_local_runs=prior_failed,
                    prior_local_cap_exhausted=prior_cap,
                    prior_merge_rejections=prior_merge_rejections,
                    frontier_builds_today=frontier_builds_today,
                )
                updates["pre_build_route"] = pre_build.model_dump()
                try:
                    ctx.audit.save_router_decisions(
                        state["run_id"],
                        RunRouterDecisions(plan=plan_route, pre_build=pre_build),
                    )
                except Exception as save_exc:  # noqa: BLE001
                    logger.debug("Could not persist pre_build router decision: %s", save_exc)
                _emit_event(
                    ctx,
                    "router_decision",
                    run_id=state["run_id"],
                    issue_number=ctx.issue.number,
                    phase="pre_build",
                    decision=pre_build.model_dump(),
                )
                logger.info(
                    "=== Pre-Build Router: route=%s tier=%s risk=%s score=%d (%s) ===",
                    pre_build.route,
                    pre_build.frontier_tier,
                    pre_build.risk_level,
                    pre_build.complexity_score,
                    "; ".join(pre_build.reasons[:2]),
                )
                if pre_build.route == "multi_step_local_build" and len(output.build_steps) >= 2:
                    eff_max_tokens = ctx.budget.configure_multi_step_budget(len(output.build_steps))
                    if eff_max_tokens != ctx.config.guardrails.max_tokens_per_issue:
                        logger.info(
                            "Scaled issue #%d uncached token budget for %d build steps: %d -> %d",
                            ctx.issue.number,
                            len(output.build_steps),
                            ctx.config.guardrails.max_tokens_per_issue,
                            eff_max_tokens,
                        )
                        _emit_event(
                            ctx,
                            "budget_updated",
                            run_id=state["run_id"],
                            issue_number=ctx.issue.number,
                            max_tokens=eff_max_tokens,
                            base_max_tokens=ctx.config.guardrails.max_tokens_per_issue,
                            build_step_count=len(output.build_steps),
                        )
                elif pre_build.route == "auto_split":
                    updates["plan_scope_issues"] = list(pre_build.reasons)
                    updates["rescope_reason"] = "; ".join(pre_build.reasons)
                    updates["router_rescope_model"] = pre_build.resolved_model
                    updates["router_rescope_effort"] = pre_build.resolved_effort
                elif pre_build.route == "frontier_build_escape":
                    updates["trigger_fallback_unblock"] = True
                    updates["fallback_reason"] = _format_plain_fallback_reason(
                        pre_build,
                        is_rework=bool(state.get("is_rework", False)),
                        prior_failed_local_runs=prior_failed,
                        prior_merge_rejections=prior_merge_rejections,
                    )
                    updates["router_escape_model"] = pre_build.resolved_model
                    updates["router_escape_effort"] = pre_build.resolved_effort
                elif pre_build.route == "needs_human":
                    updates["escalation_reason"] = "; ".join(pre_build.reasons)
            elif (
                not state.get("is_rework", False)
                and ctx.config.rescope.plan_max_files > 0
                and len(output.files_to_modify) > ctx.config.rescope.plan_max_files
                and not (
                    ctx.config.router.multi_step_build_enabled
                    and len(output.build_steps) >= 2
                )
            ):
                planned_preview = ", ".join(output.files_to_modify[:15])
                if len(output.files_to_modify) > 15:
                    planned_preview += f", ... (+{len(output.files_to_modify) - 15} more)"
                scope_msg = (
                    f"Plan requires modifying/creating {len(output.files_to_modify)} files "
                    f"(exceeds rescope.plan_max_files={ctx.config.rescope.plan_max_files}): "
                    f"{planned_preview}"
                )
                logger.warning(
                    "Plan scope tripwire triggered for issue #%d: %s",
                    ctx.issue.number,
                    scope_msg,
                )
                updates["plan_scope_issues"] = [scope_msg]
                updates["rescope_reason"] = scope_msg
            return updates
        except (RunCancelledError, RunSuspendedError):
            raise
        except BudgetExceededError as exc:
            return {
                "step_counter": step,
                "current_stage": "plan",
                "escalation_reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "plan",
                "escalation_reason": f"Plan phase failed: {exc}",
            }

    def node_build(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0)
        rework_cycles = state.get("rework_cycles", 0)
        dev_retry_cycles = state.get("dev_retry_cycles", 0)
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

        use_multi_step = (
            ctx.config.router.multi_step_build_enabled
            and len(arch_out.build_steps) >= 2
            and rework_cycles == 0
        )

        if use_multi_step:
            build_steps = list(arch_out.build_steps)
            total_steps = len(build_steps)
            step_ids = [
                (bs.step_id.strip() or f"step-{i + 1}")
                for i, bs in enumerate(build_steps)
            ]
            prev_budget_cap = ctx.budget.effective_max_tokens
            eff_max_tokens = ctx.budget.configure_multi_step_budget(total_steps)
            if eff_max_tokens != prev_budget_cap:
                logger.info(
                    "Scaled issue #%d uncached token budget for %d build steps: %d -> %d",
                    ctx.issue.number,
                    total_steps,
                    prev_budget_cap,
                    eff_max_tokens,
                )
                _emit_event(
                    ctx,
                    "budget_updated",
                    run_id=state["run_id"],
                    issue_number=ctx.issue.number,
                    max_tokens=eff_max_tokens,
                    base_max_tokens=ctx.config.guardrails.max_tokens_per_issue,
                    build_step_count=total_steps,
                )

            completed_ids: list[str] = list(state.get("completed_build_step_ids") or [])
            completed_set = set(completed_ids)

            def _steps_snapshot(
                active_idx: int | None = None,
                failed_id: str | None = None,
            ) -> list[dict[str, Any]]:
                snap: list[dict[str, Any]] = []
                for s_idx, (bs, sid_val) in enumerate(zip(build_steps, step_ids, strict=True)):
                    if sid_val in completed_set:
                        st_status = "completed"
                    elif failed_id is not None and sid_val == failed_id:
                        st_status = "failed"
                    elif active_idx is not None and s_idx == active_idx:
                        st_status = "active"
                    else:
                        st_status = "pending"
                    snap.append(
                        {
                            "step_id": sid_val,
                            "title": bs.title,
                            "index": s_idx + 1,
                            "total": total_steps,
                            "status": st_status,
                        }
                    )
                return snap

            if not completed_ids:
                resumed_ids = detect_checkpointed_build_steps(
                    ctx.handle.worktree_path,
                    ctx.handle.base_branch,
                    step_ids,
                )
                if resumed_ids:
                    completed_ids = list(resumed_ids)
                    completed_set = set(completed_ids)
                    if len(completed_ids) < total_steps:
                        resume_msg = (
                            f"Resuming multi-step Build at step {len(completed_ids) + 1}/{total_steps} "
                            f"(steps 1-{len(completed_ids)} already checkpointed on branch)"
                        )
                    else:
                        resume_msg = (
                            f"Resuming multi-step Build: all {total_steps}/{total_steps} steps "
                            "already checkpointed on branch"
                        )
                    logger.info(resume_msg)
                    _emit_event(
                        ctx,
                        "build_step_resumed",
                        run_id=state["run_id"],
                        issue_number=ctx.issue.number,
                        completed_step_ids=list(completed_ids),
                        next_step_index=min(len(completed_ids) + 1, total_steps),
                        total_steps=total_steps,
                        max_tokens=eff_max_tokens,
                        message=resume_msg,
                        build_steps=_steps_snapshot(active_idx=None),
                    )

            _update_issue_status(
                ctx,
                run_id=state["run_id"],
                stage="build",
                status=StatusLabel.IN_PROGRESS,
                rework_cycles=rework_cycles,
                detail=f"Multi-step local Build ({len(completed_ids)}/{total_steps} completed)...",
            )

            # On PR reworks (`is_rework=True`), seed base PR Merge Gate feedback so every rework
            # step has the authoritative review comments even after earlier step retry errors clear.
            base_pr_feedback = ""
            if state.get("is_rework", False) and (ctx.existing_pr is not None or ctx.issue.comments):
                _, base_pr_feedback = _extract_rework_context(ctx.issue, ctx.existing_pr)
                base_pr_feedback = base_pr_feedback.strip()

            # Retry feedback and dev_retry_cycle apply ONLY to the currently failing step being
            # resumed; once that step succeeds, subsequent steps start fresh at retry 0.
            current_step_retry = dev_retry_cycles
            current_feedback = (state.get("rework_feedback") or "").strip() or base_pr_feedback
            current_prev_dev = prev_dev_out if dev_retry_cycles > 0 else None
            step_summaries: list[str] = []
            accumulated_files: set[str] = set()
            any_conflicts_resolved = False
            latest_evidence: list[Any] = []

            try:
                for idx, (build_step, sid) in enumerate(
                    zip(build_steps, step_ids, strict=True)
                ):
                    if sid in completed_set:
                        step_summaries.append(f"{sid}: {build_step.title}")
                        continue

                    check_pause_or_cancel(
                        stage="build",
                        detail=(
                            f"Paused before Build step {idx + 1}/{total_steps}: {build_step.title}"
                        ),
                        pause_controller=ctx.pause_controller,
                        cancel_event=ctx.cancel_event,
                        run_id=state["run_id"],
                        issue_number=ctx.issue.number,
                        budget=ctx.budget,
                        on_event=ctx.on_event,
                    )

                    step += 1
                    completed_objs = [
                        bs
                        for bs, bs_id in zip(build_steps, step_ids, strict=True)
                        if bs_id in completed_set
                    ]
                    upcoming_objs = build_steps[idx + 1 :]
                    action_text = f"Build step {idx + 1}/{total_steps}: {build_step.title}"
                    logger.info(
                        "=== Phase %d: Build Step %d/%d [%s] '%s' (issue #%d, retry=%d) ===",
                        step,
                        idx + 1,
                        total_steps,
                        sid,
                        build_step.title,
                        ctx.issue.number,
                        current_step_retry,
                    )
                    _emit_event(
                        ctx,
                        "build_step_started",
                        run_id=state["run_id"],
                        issue_number=ctx.issue.number,
                        step_id=sid,
                        step_index=idx + 1,
                        total_steps=total_steps,
                        title=build_step.title,
                        files_to_modify=list(build_step.files_to_modify),
                        retry_cycle=current_step_retry,
                        max_tokens=ctx.budget.effective_max_tokens,
                        current_action=action_text,
                        build_steps=_steps_snapshot(active_idx=idx),
                    )
                    try:
                        with run_execution_control(active_build_step_id=sid):
                            step_output, transcript, usage = run_developer(
                                gateway=ctx.gateway,
                                config=ctx.config,
                                workspace=ctx.workspace,
                                handle=ctx.handle,
                                target_config=ctx.target_config,
                                issue=ctx.issue,
                                po_output=po_out,
                                architect_output=arch_out,
                                conflict_info=ctx.handle.conflict_info,
                                rework_feedback=current_feedback,
                                rework_cycle=rework_cycles,
                                dev_retry_cycle=current_step_retry,
                                previous_developer_output=current_prev_dev,
                                budget=ctx.budget,
                                repo_instructions_source=ctx.repo_instructions_source,
                                repo_instructions=ctx.repo_instructions,
                                parent_story_context=ctx.parent_story_context,
                                on_event=_role_event_forwarder(ctx, state["run_id"]),
                                phase_skill=ctx.phase_skills.get("build"),
                                active_build_step=build_step,
                                build_step_index=idx,
                                total_build_steps=total_steps,
                                completed_build_steps=completed_objs,
                                upcoming_build_steps=upcoming_objs,
                            )
                    except StructuredOutputParseError as parse_exc:
                        logger.warning(
                            "Build Step %d/%d [%s] failed structured JSON parsing (%s); "
                            "converting to retryable step failure while preserving %d checkpoint(s)",
                            idx + 1,
                            total_steps,
                            sid,
                            parse_exc,
                            len(completed_ids),
                        )
                        step_output = DeveloperOutput(
                            summary=(
                                f"Build step `{sid}` failed to emit valid DeveloperOutput JSON; "
                                "retrying in a fresh context."
                            ),
                            files_changed=sorted(ctx.workspace.get_changed_files(ctx.handle)),
                            local_checks_passed=False,
                            failures=[
                                f"Structured output parse failed: {parse_exc}. "
                                "Write files incrementally (smaller write_file/edit_file chunks) "
                                "and emit a concise valid DeveloperOutput JSON object when done."
                            ],
                            completed_step_ids=list(completed_ids),
                        )
                        transcript = []
                        usage = TokenUsage()
                    if (
                        ctx.target_config.stack == "generic"
                        and ctx.config.target_repo_config_override is None
                    ):
                        refreshed = TargetRepoConfig.load_or_detect(ctx.handle.worktree_path)
                        if refreshed.stack != "generic":
                            logger.info(
                                "Detected stack after step %d/%d: %s (%s)",
                                idx + 1,
                                total_steps,
                                refreshed.stack,
                                refreshed.source,
                            )
                            ctx.target_config = refreshed

                    if _clear_resolved_conflicts_if_clean(
                        ctx,
                        run_id=state["run_id"],
                        stage="build",
                    ):
                        any_conflicts_resolved = True

                    if step_output.local_checks_passed:
                        checkpoint_msg = _format_build_step_checkpoint_message(
                            idx + 1,
                            total_steps,
                            sid,
                            build_step.title,
                        )
                        checkpoint_committed = bool(
                            ctx.workspace.commit_all(ctx.handle, checkpoint_msg)
                        )
                        checkpoint_pushed = (
                            _try_push_checkpoint(ctx, label=f"step-{idx + 1}/{total_steps} ({sid})")
                            if checkpoint_committed
                            else False
                        )
                        completed_ids.append(sid)
                        completed_set.add(sid)
                        step_output.completed_step_ids = list(completed_ids)
                        accumulated_files.update(step_output.files_changed)
                        any_conflicts_resolved = (
                            any_conflicts_resolved or step_output.conflicts_resolved
                        )
                        latest_evidence = list(step_output.command_evidence)
                        step_summaries.append(
                            f"{sid}: {step_output.summary or build_step.title}"
                        )

                        _record_role_step(
                            ctx,
                            run_id=state["run_id"],
                            role=RoleName.BUILD,
                            model=ctx.config.role_config(RoleName.BUILD).model,
                            iteration=step,
                            decision="completed",
                            usage=usage,
                            transcript=transcript,
                            structured_output={
                                **step_output.model_dump(),
                                "build_step_id": sid,
                                "build_step_index": idx + 1,
                                "build_step_total": total_steps,
                                "build_step_title": build_step.title,
                                "checkpoint_committed": checkpoint_committed,
                                "checkpoint_pushed": checkpoint_pushed,
                            },
                            rework_cycles=rework_cycles,
                            summary=(
                                f"[Step {idx + 1}/{total_steps}: {build_step.title}] "
                                f"{step_output.summary or 'completed'}"
                            ),
                        )
                        _emit_event(
                            ctx,
                            "build_step_completed",
                            run_id=state["run_id"],
                            issue_number=ctx.issue.number,
                            step_id=sid,
                            step_index=idx + 1,
                            total_steps=total_steps,
                            title=build_step.title,
                            status="completed",
                            checkpoint_committed=checkpoint_committed,
                            checkpoint_message=checkpoint_msg,
                            files_changed=list(step_output.files_changed),
                            current_action=f"Completed step {idx + 1}/{total_steps}: {build_step.title}",
                            build_steps=_steps_snapshot(active_idx=None),
                        )
                        logger.info(
                            "=== Build Step %d/%d [%s] PASSED (checkpoint=%s, tokens=%d) ===",
                            idx + 1,
                            total_steps,
                            sid,
                            checkpoint_committed,
                            usage.total_tokens,
                        )
                        # Advance cleanly with zero stale retry state carried into the next step.
                        current_step_retry = 0
                        current_feedback = base_pr_feedback
                        current_prev_dev = None
                    else:
                        step_output.completed_step_ids = list(completed_ids)
                        _record_role_step(
                            ctx,
                            run_id=state["run_id"],
                            role=RoleName.BUILD,
                            model=ctx.config.role_config(RoleName.BUILD).model,
                            iteration=step,
                            decision="fail",
                            usage=usage,
                            transcript=transcript,
                            structured_output={
                                **step_output.model_dump(),
                                "build_step_id": sid,
                                "build_step_index": idx + 1,
                                "build_step_total": total_steps,
                                "build_step_title": build_step.title,
                            },
                            rework_cycles=rework_cycles,
                            summary=(
                                f"[Step {idx + 1}/{total_steps}: {build_step.title}] "
                                "Local verification failed; retrying in fresh context."
                            ),
                        )
                        _emit_event(
                            ctx,
                            "build_step_completed",
                            run_id=state["run_id"],
                            issue_number=ctx.issue.number,
                            step_id=sid,
                            step_index=idx + 1,
                            total_steps=total_steps,
                            title=build_step.title,
                            status="failed",
                            failures=list(step_output.failures),
                            current_action=f"Step {idx + 1}/{total_steps} failed: {build_step.title}",
                            build_steps=_steps_snapshot(active_idx=None, failed_id=sid),
                        )
                        logger.warning(
                            "=== Build Step %d/%d [%s] FAILED (completed_steps=%d/%d, tokens=%d) ===",
                            idx + 1,
                            total_steps,
                            sid,
                            len(completed_ids),
                            total_steps,
                            usage.total_tokens,
                        )
                        step_feedback = format_verification_failures(
                            header=(
                                f"Build Step {idx + 1}/{total_steps} "
                                f"({sid}: {build_step.title}) Local Verification Failed"
                            ),
                            summary=(
                                f"Build step `{sid}` ({build_step.title}) failed local verification; "
                                "earlier checkpointed steps remain intact on the branch. "
                                "Retrying this step in a fresh context."
                            ),
                            failures=step_output.failures,
                            evidence=step_output.command_evidence,
                        )
                        ratcheted_feedback, ratchet_state = _apply_retry_regression_ratchet(
                            ctx,
                            state,
                            step_key=sid,
                            output=step_output,
                            new_feedback=step_feedback,
                        )
                        step_updates: FactoryGraphState = {
                            "step_counter": step,
                            "current_stage": "build",
                            "completed_build_step_ids": completed_ids,
                            "active_build_step_id": sid,
                            "developer_output": step_output.model_dump(),
                            "last_rejecting_gate": "build_verification",
                            "rework_feedback": ratcheted_feedback,
                            "conflicts_resolved": bool(
                                state.get("conflicts_resolved") or any_conflicts_resolved
                            ),
                        }
                        step_updates.update(ratchet_state)
                        return step_updates

                # All steps succeeded! Aggregate branch-wide DeveloperOutput for Test/Publish.
                branch_changed = ctx.workspace.get_changed_files(ctx.handle)
                all_changed = sorted(set(branch_changed) | accumulated_files)
                aggregated_output = DeveloperOutput(
                    summary=(
                        f"Completed {total_steps}/{total_steps} build steps on branch: "
                        + "; ".join(step_summaries)
                    ),
                    files_changed=all_changed,
                    conflicts_resolved=any_conflicts_resolved,
                    local_checks_passed=True,
                    command_evidence=latest_evidence,
                    failures=[],
                    completed_step_ids=list(completed_ids),
                )
                done_updates: FactoryGraphState = {
                    "step_counter": step,
                    "current_stage": "build",
                    "completed_build_step_ids": completed_ids,
                    "active_build_step_id": "",
                    "dev_retry_cycles": 0,
                    "rework_feedback": "",
                    "developer_output": aggregated_output.model_dump(),
                    "conflicts_resolved": bool(
                        state.get("conflicts_resolved") or any_conflicts_resolved
                    ),
                    "sandbox_tooling_gaps": _merge_sandbox_tooling_gaps(
                        state.get("sandbox_tooling_gaps"),
                        *_extract_gaps_from_evidence(latest_evidence),
                    ),
                }
                done_updates.update(_clear_retry_ratchet_state())
                return done_updates
            except (RunCancelledError, RunSuspendedError):
                raise
            except (BudgetExceededError, EnvironmentToolchainError) as exc:
                return {
                    "step_counter": step,
                    "current_stage": "build",
                    "completed_build_step_ids": completed_ids,
                    "escalation_reason": str(exc),
                    "sandbox_tooling_gaps": _merge_sandbox_tooling_gaps(
                        state.get("sandbox_tooling_gaps"),
                        _extract_gap_from_exception(exc),
                    ),
                }
            except Exception as exc:  # noqa: BLE001
                return {
                    "step_counter": step,
                    "current_stage": "build",
                    "completed_build_step_ids": completed_ids,
                    "escalation_reason": f"Build phase failed: {exc}",
                }

        # Single-pass Build (small stories, disabled multi-step, or targeted rework pass)
        step += 1
        logger.info(
            "=== Phase %d: Build (issue #%d, rework=%d, retry=%d) ===",
            step,
            ctx.issue.number,
            rework_cycles,
            dev_retry_cycles,
        )
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="build",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=rework_cycles,
        )
        try:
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
                    parent_story_context=ctx.parent_story_context,
                    on_event=_role_event_forwarder(ctx, state["run_id"]),
                    phase_skill=ctx.phase_skills.get("build"),
                )
            except StructuredOutputParseError as parse_exc:
                logger.warning(
                    "Build phase failed structured JSON parsing (%s); "
                    "converting to retryable build verification failure",
                    parse_exc,
                )
                output = DeveloperOutput(
                    summary=(
                        "Build failed to emit valid DeveloperOutput JSON; "
                        "retrying in a fresh context."
                    ),
                    files_changed=sorted(ctx.workspace.get_changed_files(ctx.handle)),
                    local_checks_passed=False,
                    failures=[
                        f"Structured output parse failed: {parse_exc}. "
                        "Write files incrementally (smaller write_file/edit_file chunks) "
                        "and emit a concise valid DeveloperOutput JSON object when done."
                    ],
                )
                transcript = []
                usage = TokenUsage()
            # Re-detect target stack if repo started empty/generic and Build scaffolded build files.
            if ctx.target_config.stack == "generic" and ctx.config.target_repo_config_override is None:
                refreshed = TargetRepoConfig.load_or_detect(ctx.handle.worktree_path)
                if refreshed.stack != "generic":
                    logger.info(
                        "Detected stack after implementation: %s (%s)",
                        refreshed.stack,
                        refreshed.source,
                    )
                    ctx.target_config = refreshed
            cleared_conflicts = _clear_resolved_conflicts_if_clean(
                ctx,
                run_id=state["run_id"],
                stage="build",
            )
            dev_decision = "completed" if output.local_checks_passed else "fail"
            _record_role_step(
                ctx,
                run_id=state["run_id"],
                role=RoleName.BUILD,
                model=ctx.config.role_config(RoleName.BUILD).model,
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
                        "Build local verification checks failed; retrying in fresh context."
                    )
                ),
            )
            logger.info(
                "=== Build done: files_changed=%d local_checks_passed=%s (tokens=%d) ===",
                len(output.files_changed),
                output.local_checks_passed,
                usage.total_tokens,
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "build",
                "developer_output": output.model_dump(),
                "conflicts_resolved": bool(state.get("conflicts_resolved") or cleared_conflicts),
                "sandbox_tooling_gaps": _merge_sandbox_tooling_gaps(
                    state.get("sandbox_tooling_gaps"),
                    *_extract_gaps_from_evidence(output.command_evidence),
                ),
            }
            if not output.local_checks_passed:
                updates["last_rejecting_gate"] = "build_verification"
                build_failure_block = format_verification_failures(
                    header="Build Local Verification Failed",
                    summary=(
                        "Build exhausted its turn without passing local verification checks; "
                        "retrying in a fresh context before Test."
                    ),
                    failures=output.failures,
                    evidence=output.command_evidence,
                )
                upstream_feedback = _extract_upstream_review_feedback(
                    str(state.get("rework_feedback") or "")
                )
                prior_marker = "## Previous Unresolved Feedback"
                combined_feedback = (
                    f"{build_failure_block}\n\n{prior_marker}\n{upstream_feedback}"
                    if upstream_feedback
                    else build_failure_block
                )
                ratcheted_feedback, ratchet_state = _apply_retry_regression_ratchet(
                    ctx,
                    state,
                    step_key="__single__",
                    output=output,
                    new_feedback=combined_feedback,
                )
                updates["rework_feedback"] = ratcheted_feedback
                updates.update(ratchet_state)
            else:
                updates.update(_clear_retry_ratchet_state())
            return updates
        except (RunCancelledError, RunSuspendedError):
            raise
        except (BudgetExceededError, EnvironmentToolchainError) as exc:
            return {
                "step_counter": step,
                "current_stage": "build",
                "escalation_reason": str(exc),
                "sandbox_tooling_gaps": _merge_sandbox_tooling_gaps(
                    state.get("sandbox_tooling_gaps"),
                    _extract_gap_from_exception(exc),
                ),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "build",
                "escalation_reason": f"Build phase failed: {exc}",
            }

    def node_test(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        # Re-detect target stack if repo started empty/generic and Build scaffolded build files.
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
            "=== Phase %d: Test (issue #%d, stack=%s) ===",
            step,
            ctx.issue.number,
            ctx.target_config.stack,
        )
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="test",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=state.get("rework_cycles", 0),
        )
        po_out = (
            ProductOwnerOutput.model_validate(state["po_output"])
            if state.get("po_output")
            else None
        )
        arch_out = (
            ArchitectOutput.model_validate(state["architect_output"])
            if state.get("architect_output")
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
                sandbox_config=ctx.sandbox_config,
                architect_output=arch_out,
                audit=ctx.audit,
                run_id=state["run_id"],
                phase_skill=ctx.phase_skills.get("test"),
            )
            _record_role_step(
                ctx,
                run_id=state["run_id"],
                role=RoleName.TEST,
                model=(
                    ctx.config.role_config(RoleName.TEST).model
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
                "=== Test done: decision=%s commands=%d (tokens=%d) ===",
                output.decision,
                len(output.command_evidence),
                usage.total_tokens,
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "test",
                "qa_output": output.model_dump(),
                "ui_verification": (
                    output.ui_verification.model_dump()
                    if output.ui_verification is not None
                    else None
                ),
                "sandbox_tooling_gaps": _merge_sandbox_tooling_gaps(
                    state.get("sandbox_tooling_gaps"),
                    *_extract_gaps_from_evidence(output.command_evidence),
                ),
            }
            if output.decision == "fail":
                updates["last_rejecting_gate"] = "test"
                test_feedback = format_verification_failures(
                    header="Test Verification Gate Failed",
                    summary=output.summary,
                    failures=output.failures,
                    evidence=output.command_evidence,
                )
                updates["rework_feedback"] = test_feedback
                updates.update(
                    _snapshot_retry_baseline(
                        ctx,
                        step_key="__single__",
                        evidence=output.command_evidence,
                        failures=output.failures,
                        feedback=test_feedback,
                    )
                )
            else:
                updates.update(_clear_retry_ratchet_state())
            return updates
        except (RunCancelledError, RunSuspendedError):
            raise
        except (BudgetExceededError, EnvironmentToolchainError) as exc:
            return {
                "step_counter": step,
                "current_stage": "test",
                "escalation_reason": str(exc),
                "sandbox_tooling_gaps": _merge_sandbox_tooling_gaps(
                    state.get("sandbox_tooling_gaps"),
                    _extract_gap_from_exception(exc),
                ),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "test",
                "escalation_reason": f"Test phase failed: {exc}",
            }

    def node_review(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0)
        rework_cycles = state.get("rework_cycles", 0)
        po_out = (
            ProductOwnerOutput.model_validate(state["po_output"])
            if state.get("po_output")
            else None
        )
        arch_out = ArchitectOutput.model_validate(state["architect_output"])
        qa_out = (
            QATestOutput.model_validate(state["qa_output"])
            if state.get("qa_output")
            else None
        )
        ui_ver = (
            UIVerificationReport.model_validate(state["ui_verification"])
            if state.get("ui_verification")
            else None
        )

        changed_files = ctx.workspace.get_changed_files(ctx.handle)
        adv_cfg = ctx.config.adversarial_security
        routing = plan_specialist_reviews(
            changed_files=changed_files,
            protected_paths=ctx.target_config.protected_paths,
            architect_risk_surfaces=list(arch_out.risk_surfaces),
            adversarial_security_paths=ctx.target_config.adversarial_security_paths,
            trigger_on_protected_paths=adv_cfg.trigger_on_protected_paths,
            adversarial_risk_surfaces=adv_cfg.trigger_on_risk_surfaces,
        )
        suppress_standalone_adv = should_suppress_standalone_adversarial_security(
            ctx.config,
            inline_merge_enabled=_inline_merge_gate_enabled(),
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
            adversarial_security_required=(
                routing.adversarial_security_required
                and adv_cfg.enabled
                and not suppress_standalone_adv
            ),
            adversarial_security_consolidated=(
                routing.adversarial_security_required and suppress_standalone_adv
            ),
            adversarial_security_paths_hit=routing.adversarial_security_paths_hit,
            adversarial_security_reasons=routing.adversarial_security_reasons,
        )

        previous_review_bundle = (
            SpecialistReviewBundle.model_validate(state["review_bundle"])
            if state.get("review_bundle")
            else None
        )
        reviews: dict[str, CodeReviewOutput] = {}
        rejection_blocks: list[str] = []
        warning_notes: list[str] = []

        try:
            for reviewer_role in routing.reviewers:
                check_pause_or_cancel(
                    stage=reviewer_role.value,
                    detail=f"Paused before {reviewer_role.value.replace('_', ' ')}",
                    pause_controller=ctx.pause_controller,
                    cancel_event=ctx.cancel_event,
                    run_id=state["run_id"],
                    issue_number=ctx.issue.number,
                    budget=ctx.budget,
                    on_event=ctx.on_event,
                )
                step += 1
                logger.info(
                    "=== Phase %d: Review (%s, issue #%d) ===",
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
                prev_review_for_role = (
                    previous_review_bundle.reviews.get(reviewer_role.value)
                    if previous_review_bundle is not None
                    else None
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
                    ui_verification=ui_ver,
                    qa_command_evidence=(qa_out.command_evidence if qa_out is not None else None),
                    on_event=_role_event_forwarder(ctx, state["run_id"]),
                    phase_skill=ctx.phase_skills.get(reviewer_role.value),
                    rework_cycle=rework_cycles,
                    previous_review=prev_review_for_role,
                    existing_pr=ctx.existing_pr,
                    target_config=ctx.target_config,
                )
                if reviewer_role == RoleName.CODE_REVIEW:
                    has_conflicts = bool(ctx.workspace.find_unresolved_conflicts(ctx.handle))
                    if apply_code_review_minor_only_guard(
                        output,
                        issue_number=ctx.issue.number,
                        has_unresolved_conflicts=has_conflicts,
                    ):
                        warning_notes.append(
                            f"Code Review auto-approved ({len(output.findings)} minor-only finding(s))."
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
                    if ctx.config.guardrails.short_circuit_reviewers_on_reject:
                        remaining = [
                            r.value for r in routing.reviewers if r.value not in reviews
                        ]
                        if remaining:
                            logger.info(
                                "Short-circuiting remaining specialist reviewer(s) (%s) after "
                                "%s rejected issue #%d to save inference budget.",
                                ", ".join(remaining),
                                reviewer_role.value,
                                ctx.issue.number,
                            )
                            break

            # Risk-tiered Frontier Adversarial Security Review runs immediately after local
            # specialist reviews pass UNLESS consolidated into the single-pass Frontier Merge gate
            # (`router.consolidate_adversarial_and_merge=True` with inline merge enabled) so we
            # never double-bill Frontier on the same PR.
            if (
                not rejection_blocks
                and routing.adversarial_security_required
                and adv_cfg.enabled
                and suppress_standalone_adv
            ):
                logger.info(
                    "Consolidating Frontier Adversarial Security Review into the single-pass "
                    "Frontier Merge gate for issue #%d (router.consolidate_adversarial_and_merge=True).",
                    ctx.issue.number,
                )
            elif not rejection_blocks and routing.adversarial_security_required and adv_cfg.enabled:
                check_pause_or_cancel(
                    stage=RoleName.ADVERSARIAL_SECURITY.value,
                    detail="Paused before Frontier Adversarial Security Review",
                    pause_controller=ctx.pause_controller,
                    cancel_event=ctx.cancel_event,
                    run_id=state["run_id"],
                    issue_number=ctx.issue.number,
                    budget=ctx.budget,
                    on_event=ctx.on_event,
                )
                step += 1
                logger.info(
                    "=== Phase %d: Frontier Adversarial Security Review (issue #%d, provider=%s/%s) ===",
                    step,
                    ctx.issue.number,
                    adv_cfg.provider,
                    adv_cfg.model,
                )
                _update_issue_status(
                    ctx,
                    run_id=state["run_id"],
                    stage=RoleName.ADVERSARIAL_SECURITY.value,
                    status=StatusLabel.IN_PROGRESS,
                    rework_cycles=rework_cycles,
                    detail=(
                        f"High-risk security surface detected ({'; '.join(routing.adversarial_security_reasons)}); "
                        f"running Frontier Adversarial Security Review via `{adv_cfg.provider}/{adv_cfg.model}`..."
                    ),
                )
                try:
                    (
                        adv_output,
                        adv_transcript,
                        adv_usage,
                        adv_model_label,
                        adv_audit_decision,
                    ) = run_adversarial_security_review(
                        config=ctx.config,
                        workspace=ctx.workspace,
                        handle=ctx.handle,
                        issue=ctx.issue,
                        po_output=po_out,
                        architect_output=arch_out,
                        routing=routing,
                        repo_instructions_source=ctx.repo_instructions_source,
                        repo_instructions=ctx.repo_instructions,
                        phase_skill=ctx.phase_skills.get(RoleName.SECURITY_REVIEW.value),
                        frontier_registry=ctx.frontier_registry,
                        provider_override=ctx.adversarial_security_provider,
                        on_event=_role_event_forwarder(ctx, state["run_id"]),
                    )
                    ctx.budget.record(adv_usage)
                    _record_role_step(
                        ctx,
                        run_id=state["run_id"],
                        role=RoleName.ADVERSARIAL_SECURITY,
                        model=adv_model_label,
                        iteration=step,
                        decision=adv_audit_decision,
                        usage=adv_usage,
                        transcript=adv_transcript,
                        structured_output=adv_output.model_dump(),
                        rework_cycles=rework_cycles,
                        summary=adv_output.summary,
                    )
                    reviews[RoleName.ADVERSARIAL_SECURITY.value] = adv_output
                    logger.info(
                        "=== adversarial_security done: decision=%s findings=%d (tokens=%d) ===",
                        adv_audit_decision,
                        len(adv_output.findings),
                        adv_usage.total_tokens,
                    )
                    if adv_output.decision == "reject":
                        finding_lines = [
                            f"- [{f.severity}] {f.file}:{f.line or ''} {f.message} ({f.suggestion})"
                            for f in adv_output.findings
                        ]
                        rejection_blocks.append(
                            f"[adversarial_security Requested Changes]\n{adv_output.summary}\n"
                            + "\n".join(finding_lines)
                        )
                except (BudgetExceededError, RunCancelledError, RunSuspendedError):
                    raise
                except Exception as adv_exc:  # noqa: BLE001
                    err_msg = (
                        f"Frontier Adversarial Security Review ({adv_cfg.provider}/{adv_cfg.model}) "
                        f"failed: {adv_exc}"
                    )
                    if adv_cfg.on_provider_error == "needs_human":
                        logger.error("%s — escalating to status:needs-human.", err_msg)
                        return {
                            "step_counter": step,
                            "current_stage": RoleName.ADVERSARIAL_SECURITY.value,
                            "escalation_reason": err_msg,
                        }
                    logger.warning(
                        "%s — falling back to local security_review result (`on_provider_error=fallback_local`).",
                        err_msg,
                    )
                    warning_notes.append(
                        f"Warning: {err_msg}; fell back to local security_review."
                    )
                    _emit_event(
                        ctx,
                        "adversarial_security_fallback",
                        run_id=state["run_id"],
                        issue_number=ctx.issue.number,
                        provider=adv_cfg.provider,
                        model=adv_cfg.model,
                        error=str(adv_exc),
                        policy=adv_cfg.on_provider_error,
                    )

            overall_decision: Literal["approve", "reject"] = (
                "reject" if rejection_blocks else "approve"
            )
            base_summary = (
                "All review checks approved."
                if overall_decision == "approve"
                else f"{len(rejection_blocks)} reviewer(s) requested changes."
            )
            if warning_notes:
                base_summary = f"{base_summary} {' '.join(warning_notes)}"
            bundle = SpecialistReviewBundle(
                decision=overall_decision,
                routing=routing,
                reviews=reviews,
                summary=base_summary,
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "review",
                "review_bundle": bundle.model_dump(),
            }
            if overall_decision == "reject":
                updates["last_rejecting_gate"] = "review"
                updates["rework_feedback"] = "\n\n".join(rejection_blocks)
            return updates
        except (RunCancelledError, RunSuspendedError):
            raise
        except BudgetExceededError as exc:
            return {
                "step_counter": step,
                "current_stage": "review",
                "escalation_reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "review",
                "escalation_reason": f"Review phase failed: {exc}",
            }

    def node_accept(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        logger.info("=== Phase %d: Accept (issue #%d) ===", step, ctx.issue.number)
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="accept",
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
        previous_uat = (
            InternalUATOutput.model_validate(state["uat_output"])
            if state.get("uat_output")
            else None
        )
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
                phase_skill=ctx.phase_skills.get("accept"),
                rework_cycle=state.get("rework_cycles", 0),
                previous_uat=previous_uat,
                parent_story_context=ctx.parent_story_context,
                target_config=ctx.target_config,
                repo_instructions_source=ctx.repo_instructions_source,
                repo_instructions=ctx.repo_instructions,
            )
            _record_role_step(
                ctx,
                run_id=state["run_id"],
                role=RoleName.ACCEPT,
                model=ctx.config.role_config(RoleName.ACCEPT).model,
                iteration=step,
                decision=output.decision,
                usage=usage,
                transcript=transcript,
                structured_output=output.model_dump(),
                rework_cycles=state.get("rework_cycles", 0),
                summary=output.summary,
            )
            logger.info(
                "=== Accept done: decision=%s criteria=%d alignment=%d (tokens=%d) ===",
                output.decision,
                len(output.criteria_results),
                len(output.alignment_checks),
                usage.total_tokens,
            )
            updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "accept",
                "uat_output": output.model_dump(),
            }
            if output.decision == "reject":
                fix_items: list[str] = []
                idx = 1
                for label, items in (
                    ("UNMET AC", output.criteria_results),
                    ("REPO/STORY MISALIGNMENT", output.alignment_checks),
                ):
                    for c in items:
                        if c.passed:
                            continue
                        loc = f" [{c.file_path}]" if c.file_path else ""
                        line = f"{idx}. [{label}]{loc} {c.criterion}"
                        if c.evidence:
                            line += f"\n   - Finding: {c.evidence}"
                        if c.required_fix:
                            line += f"\n   - Required Fix: {c.required_fix}"
                        fix_items.append(line)
                        idx += 1
                updates["last_rejecting_gate"] = "accept"
                feedback_parts = [f"[Accept Rejected]\n{output.summary}".strip()]
                if fix_items:
                    feedback_parts.append("### Required Fixes (Target Exactly These)\n" + "\n".join(fix_items))
                if output.feedback.strip():
                    feedback_parts.append(f"### Additional Context\n{output.feedback.strip()}")
                updates["rework_feedback"] = "\n\n".join(feedback_parts)
            return updates
        except (RunCancelledError, RunSuspendedError):
            raise
        except BudgetExceededError as exc:
            return {
                "step_counter": step,
                "current_stage": "accept",
                "escalation_reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "step_counter": step,
                "current_stage": "accept",
                "escalation_reason": f"Accept phase failed: {exc}",
            }

    def node_rework_router(state: FactoryGraphState) -> FactoryGraphState:
        gate = state.get("last_rejecting_gate", "unknown")
        is_dev_retry = gate in {"build_verification", "developer_verification"}
        active_step_id = str(state.get("active_build_step_id") or "").strip()
        prev_failed_step_id = str(state.get("last_failed_build_step_id") or "").strip()
        advanced_build_step = bool(
            is_dev_retry
            and active_step_id
            and prev_failed_step_id
            and active_step_id != prev_failed_step_id
        )
        next_cycles = state.get("rework_cycles", 0) + (0 if is_dev_retry else 1)
        if is_dev_retry:
            next_dev_retries = 1 if advanced_build_step else (state.get("dev_retry_cycles", 0) + 1)
        else:
            next_dev_retries = state.get("dev_retry_cycles", 0)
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

        advanced_stage = (gate_rank > prev_furthest_rank) or advanced_build_step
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
            "last_failed_build_step_id": active_step_id if is_dev_retry else prev_failed_step_id,
            "seen_failure_keys": (seen_keys + [state_key])[-20:],
            "current_stage": "rework_router",
            "trigger_fallback_unblock": False,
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
            summary=_summarize_rework_feedback(gate, feedback),
            feedback=feedback[:4000],
        )

        try:
            ctx.budget.check()
        except BudgetExceededError as exc:
            updates["escalation_reason"] = str(exc)
            return updates

        max_build_retries = ctx.config.guardrails.max_build_retries_per_step
        max_plateau_retries = ctx.config.guardrails.max_plateau_retries_per_step
        plateau_retries = int(state.get("consecutive_plateau_retries") or 0)
        plateau_label = str(state.get("best_retry_label") or "").strip() or "unchanged score"
        stall_escalation = ""
        if is_dev_retry and max_plateau_retries > 0 and plateau_retries >= max_plateau_retries:
            stall_escalation = (
                f"Local build plateaued at '{plateau_label}' for {plateau_retries} consecutive retries "
                f"(max_plateau_retries_per_step={max_plateau_retries}) at `{gate}`.\n\n"
                f"Last feedback:\n{feedback}"
            )
        elif max_stagnant > 0 and next_stagnant >= max_stagnant:
            stall_escalation = (
                f"Pipeline stalled: {next_stagnant} consecutive cycle(s) without forward "
                f"progress at `{gate}` (rework cycles: {next_cycles}, build retries: {next_dev_retries}).\n\n"
                f"Last feedback:\n{feedback}"
            )
        elif is_dev_retry and max_build_retries > 0 and next_dev_retries >= max_build_retries:
            stall_escalation = (
                f"Exceeded maximum local Build retries ({max_build_retries}) for this step "
                f"at `{gate}`.\n\n"
                f"Last feedback:\n{feedback}"
            )
        elif not is_dev_retry and max_cycles > 0 and next_cycles > max_cycles:
            stall_escalation = (
                f"Exceeded maximum rework cycles ({max_cycles}) after rejection from "
                f"`{gate}`.\n\n"
                f"Last feedback:\n{feedback}"
            )

        fallback_cfg = ctx.config.fallback
        fallback_attempts = state.get("fallback_attempts", 0)
        can_fallback = (
            fallback_cfg.enabled
            and fallback_attempts < fallback_cfg.max_attempts_per_issue
        )
        build_retry_threshold_hit = (
            is_dev_retry
            and fallback_cfg.trigger_after_build_retries > 0
            and next_dev_retries >= fallback_cfg.trigger_after_build_retries
        )
        if can_fallback and (build_retry_threshold_hit or bool(stall_escalation)):
            updates["trigger_fallback_unblock"] = True
            updates["fallback_reason"] = stall_escalation or (
                f"Local Build failed {next_dev_retries} consecutive retry attempt(s) at `{gate}`."
            )
            return updates

        if stall_escalation:
            updates["escalation_reason"] = stall_escalation
        return updates

    def node_fallback_unblock(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        attempts = state.get("fallback_attempts", 0) + 1
        fallback_cfg = ctx.config.fallback
        escape_model = str(state.get("router_escape_model") or "").strip()
        escape_effort = str(state.get("router_escape_effort") or "").strip()
        if escape_model or escape_effort:
            fallback_cfg = fallback_cfg.model_copy(
                update={
                    "model": escape_model or fallback_cfg.model,
                    "effort": escape_effort or fallback_cfg.effort,
                }
            )
        stall_reason = (
            state.get("fallback_reason")
            or f"Local Build stalled at `{state.get('last_rejecting_gate', 'build')}`."
        )
        logger.info(
            "=== Phase %d: Fallback Unblock (issue #%d, attempt %d/%d, provider=%s/%s) ===",
            step,
            ctx.issue.number,
            attempts,
            fallback_cfg.max_attempts_per_issue,
            fallback_cfg.provider,
            fallback_cfg.model,
        )
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="fallback_unblock",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=state.get("rework_cycles", 0),
            detail=(
                f"Local Build stalled; running fallback unblock pass ({attempts}/"
                f"{fallback_cfg.max_attempts_per_issue}) via "
                f"`{fallback_cfg.provider}/{fallback_cfg.model}`..."
            ),
        )
        po_out = (
            ProductOwnerOutput.model_validate(state["po_output"])
            if state.get("po_output")
            else None
        )
        arch_out = (
            ArchitectOutput.model_validate(state["architect_output"])
            if state.get("architect_output")
            else None
        )
        effective_feedback = (state.get("rework_feedback") or "").strip()
        if not effective_feedback and state.get("is_rework"):
            _, pr_rework_detail = _extract_rework_context(ctx.issue, ctx.existing_pr)
            effective_feedback = pr_rework_detail
        try:
            result = run_fallback_unblock(
                config=fallback_cfg,
                issue=ctx.issue,
                po_output=po_out,
                architect_output=arch_out,
                target_config=ctx.target_config,
                worktree_path=ctx.handle.worktree_path,
                stall_reason=stall_reason,
                rework_feedback=effective_feedback,
                repo_instructions=ctx.repo_instructions,
                parent_story_context=ctx.parent_story_context,
                on_event=_role_event_forwarder(ctx, state["run_id"]),
            )
        except FallbackUnblockError as exc:
            logger.error("Fallback unblock failed for issue #%d: %s", ctx.issue.number, exc)
            return {
                "step_counter": step,
                "current_stage": "fallback_unblock",
                "fallback_attempts": attempts,
                "trigger_fallback_unblock": False,
                "escalation_reason": (
                    f"{stall_reason}\n\n"
                    f"Fallback unblock ({fallback_cfg.provider}/{fallback_cfg.model}) failed: {exc}"
                ),
            }

        # Frontier Assist already finished executing — record its usage without aborting on
        # local token caps so we never throw away a completed rescue or strand the issue in-progress.
        ctx.budget.record(result.usage, enforce=False)

        timeout = min(
            ctx.config.guardrails.command_timeout_seconds,
            ctx.target_config.timeouts.command_seconds,
        )
        try:
            evidence, failures, _unresolved, passed = _run_deterministic_checks(
                workspace=ctx.workspace,
                handle=ctx.handle,
                target_config=ctx.target_config,
                timeout=timeout,
                role=RoleName.FALLBACK_UNBLOCK,
                event_prefix="dev_command",
                guardrails=ctx.config.guardrails,
                on_event=_role_event_forwarder(ctx, state["run_id"]),
                sandbox_config=ctx.sandbox_config,
            )
        except EnvironmentToolchainError as exc:
            return {
                "step_counter": step,
                "current_stage": "fallback_unblock",
                "fallback_attempts": attempts,
                "trigger_fallback_unblock": False,
                "escalation_reason": str(exc),
                "sandbox_tooling_gaps": _merge_sandbox_tooling_gaps(
                    state.get("sandbox_tooling_gaps"),
                    _extract_gap_from_exception(exc),
                ),
            }

        cleared_conflicts = _clear_resolved_conflicts_if_clean(
            ctx,
            run_id=state["run_id"],
            stage="fallback_unblock",
        )
        changed_files = ctx.workspace.get_changed_files(ctx.handle)
        dev_out = DeveloperOutput(
            summary=f"[Fallback Unblock via {result.provider}/{result.model}] {result.summary}",
            files_changed=changed_files,
            conflicts_resolved=True,
            local_checks_passed=passed,
            command_evidence=evidence,
            failures=failures,
            notes=f"Unblock duration: {result.duration_seconds}s",
        )
        _record_role_step(
            ctx,
            run_id=state["run_id"],
            role=RoleName.FALLBACK_UNBLOCK,
            model=f"{result.provider}/{result.model} ({result.effort})",
            iteration=step,
            decision="completed" if passed else "fail",
            usage=result.usage,
            transcript=[],
            structured_output=dev_out.model_dump(),
            rework_cycles=state.get("rework_cycles", 0),
            summary=dev_out.summary,
        )

        if passed:
            logger.info(
                "=== Fallback Unblock PASSED for issue #%d (%d files changed, %.1fs) ===",
                ctx.issue.number,
                len(changed_files),
                result.duration_seconds,
            )
            if ctx.config.guardrails.push_checkpoints_to_remote:
                try:
                    if not ctx.workspace.find_unresolved_conflicts(ctx.handle):
                        committed_fb = ctx.workspace.commit_all(
                            ctx.handle,
                            f"{WIP_CHECKPOINT_COMMIT_PREFIX} after Frontier assist (#{ctx.issue.number})",
                        )
                        if committed_fb:
                            _try_push_checkpoint(ctx, label="fallback-unblock")
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Could not checkpoint fallback_unblock commit: %s", exc)
            passed_updates: FactoryGraphState = {
                "step_counter": step,
                "current_stage": "fallback_unblock",
                "fallback_attempts": attempts,
                "trigger_fallback_unblock": False,
                "stagnant_cycles": 0,
                "dev_retry_cycles": 0,
                "conflicts_resolved": bool(state.get("conflicts_resolved") or cleared_conflicts),
                "developer_output": dev_out.model_dump(),
            }
            passed_updates.update(_clear_retry_ratchet_state())
            return passed_updates

        failure_summary = format_verification_failures(
            header="Fallback Unblock Verification Failed",
            summary=(
                f"Frontier assist ({result.provider}/{result.model}) finished, but deterministic "
                "verification checks still failed."
            ),
            failures=failures,
            evidence=evidence,
        )
        headline = _summarize_rework_feedback("fallback_unblock", failure_summary)
        return {
            "step_counter": step,
            "current_stage": "fallback_unblock",
            "fallback_attempts": attempts,
            "trigger_fallback_unblock": False,
            "conflicts_resolved": bool(state.get("conflicts_resolved") or cleared_conflicts),
            "developer_output": dev_out.model_dump(),
            "escalation_reason": (
                f"Frontier assist finished, but verification failed: {headline}\n\n"
                f"{failure_summary}\n\n"
                f"Prior trigger: {stall_reason}"
            ),
        }

    def node_publish(state: FactoryGraphState) -> FactoryGraphState:
        rework_cycles = state.get("rework_cycles", 0)
        step = state.get("step_counter", 0) + 1
        _emit_event(
            ctx,
            "stage_started",
            run_id=state["run_id"],
            issue_number=ctx.issue.number,
            stage="publish",
            rework_cycles=rework_cycles,
            usage=ctx.budget.usage.model_dump(),
        )
        unresolved = ctx.workspace.find_unresolved_conflicts(ctx.handle)
        if unresolved:
            conflict_reason = (
                f"Refusing to publish PR: unresolved merge conflict markers remain in "
                f"{', '.join(unresolved)}"
            )
            _emit_event(
                ctx,
                "stage_completed",
                run_id=state["run_id"],
                issue_number=ctx.issue.number,
                role="publish",
                stage="publish",
                model="deterministic-publish",
                iteration=step,
                decision="fail",
                rework_cycles=rework_cycles,
                usage=TokenUsage().model_dump(),
                total_usage=ctx.budget.usage.model_dump(),
                summary=conflict_reason,
            )
            return {
                "step_counter": step,
                "current_stage": "publish",
                "escalation_reason": conflict_reason,
            }

        try:
            commit_msg = (
                f"fix: address review feedback for #{ctx.issue.number}"
                if state.get("is_rework")
                else f"feat: implement #{ctx.issue.number} - {ctx.issue.title}"
            )
            squashed_wip = _squash_local_step_checkpoints(
                ctx.handle.worktree_path,
                ctx.handle.base_branch,
                only_trailing_step_commits=bool(state.get("is_rework")),
            )
            ctx.workspace.commit_all(ctx.handle, commit_msg)
            final_diff = ctx.workspace.get_diff(ctx.handle, against_base=True)
            ctx.audit.save_diff_artifact(state["run_id"], final_diff)
            if squashed_wip:
                try:
                    ctx.workspace.push_branch(ctx.handle, force_with_lease=True)
                except TypeError:
                    ctx.workspace.push_branch(ctx.handle)
            else:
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
                state.get("conflicts_resolved")
                or (ctx.handle.conflict_info and ctx.handle.conflict_info.has_conflicts)
            )
            run_provenance = ctx.audit.get_run_provenance(state["run_id"])
            pr_body = render_pr_description(
                issue=ctx.issue,
                architect=arch_out,
                developer=dev_out,
                review_bundle=rev_bundle,
                qa=qa_out,
                uat=uat_out,
                rework_cycles=rework_cycles,
                conflicts_auto_resolved=conflicts_resolved,
                provenance=run_provenance,
            )
            pr_title = f"[Factory #{ctx.issue.number}] {ctx.issue.title}"
            pr = ctx.github.open_or_update_pr(
                head_branch=ctx.handle.branch_name,
                base_branch=ctx.handle.base_branch,
                title=pr_title,
                body=pr_body,
            )
            ctx.github.set_status_label(ctx.issue.number, StatusLabel.READY_FOR_MERGE)
            _update_issue_status(
                ctx,
                run_id=state["run_id"],
                stage="publish",
                status=StatusLabel.READY_FOR_MERGE,
                rework_cycles=rework_cycles,
                pr_url=pr.html_url,
                detail=(
                    "Deterministic tests and integrity checks passed on rework. "
                    "PR updated and sent straight to the Merge gate."
                    if rev_bundle is None and uat_out is None
                    else "Test, Review, and Accept phases all passed. PR published and ready for Merge."
                ),
            )
            _emit_event(
                ctx,
                "stage_completed",
                run_id=state["run_id"],
                issue_number=ctx.issue.number,
                role="publish",
                stage="publish",
                model="deterministic-publish",
                iteration=step,
                decision="published",
                rework_cycles=rework_cycles,
                usage=TokenUsage().model_dump(),
                total_usage=ctx.budget.usage.model_dump(),
                summary=f"Published PR #{pr.number}: {pr.html_url}",
                pr_number=pr.number,
                pr_url=pr.html_url,
            )
            return {
                "step_counter": step,
                "current_stage": "publish",
                "final_status": StatusLabel.READY_FOR_MERGE.value,
                "pr_number": pr.number,
                "pr_url": pr.html_url,
            }
        except (RunCancelledError, RunSuspendedError):
            raise
        except Exception as exc:  # noqa: BLE001
            fail_reason = f"Failed to publish PR: {exc}"
            _emit_event(
                ctx,
                "stage_completed",
                run_id=state["run_id"],
                issue_number=ctx.issue.number,
                role="publish",
                stage="publish",
                model="deterministic-publish",
                iteration=step,
                decision="fail",
                rework_cycles=rework_cycles,
                usage=TokenUsage().model_dump(),
                total_usage=ctx.budget.usage.model_dump(),
                summary=fail_reason,
            )
            return {
                "step_counter": step,
                "current_stage": "publish",
                "escalation_reason": fail_reason,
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

    def _count_prior_self_heals(
        issue_obj: GitHubIssue,
        pr_obj: PullRequestInfo | None = None,
    ) -> int:
        count = 0
        seen: set[int] = set()
        for c in issue_obj.comments:
            if c.id in seen:
                continue
            seen.add(c.id)
            if SELF_HEAL_COMMENT_MARKER in (c.body or ""):
                count += 1
        if pr_obj is not None:
            for c in pr_obj.comments:
                if c.id in seen:
                    continue
                seen.add(c.id)
                if SELF_HEAL_COMMENT_MARKER in (c.body or ""):
                    count += 1
        return count

    def node_mark_needs_human(state: FactoryGraphState) -> FactoryGraphState:
        raw_reason = state.get("escalation_reason", "Escalated to human triage.")
        stage_name = state.get("current_stage", "needs_human")
        self_heal_cfg = ctx.config.self_heal

        if self_heal_cfg.enabled:
            prior_heals = _count_prior_self_heals(ctx.issue, ctx.existing_pr)
            frontier_builds_today = ctx.audit.count_frontier_build_escapes_since(
                hours=24,
                target_repo=ctx.config.target_repo,
            )
            assessment = assess_failure_for_self_heal(
                reason=raw_reason,
                stage=stage_name,
                is_rework=bool(state.get("is_rework", False)),
                has_existing_pr=ctx.existing_pr is not None or state.get("pr_number") is not None,
                prior_self_heals=prior_heals,
                max_self_heals=self_heal_cfg.max_heals_per_issue,
                frontier_builds_today=frontier_builds_today,
                max_frontier_builds_per_day=ctx.config.router.max_frontier_builds_per_day,
                fallback_enabled=ctx.config.fallback.enabled,
                allow_frontier_assist_recovery=self_heal_cfg.allow_frontier_assist_recovery,
                auto_invalidate_plan_cache=self_heal_cfg.auto_invalidate_plan_cache,
            )
            _emit_event(
                ctx,
                "self_heal_assessed",
                run_id=state["run_id"],
                issue_number=ctx.issue.number,
                bucket=assessment.bucket,
                heal_action=assessment.heal_action,
                suspected_factory_bug=assessment.suspected_factory_bug,
                factory_bug_signature=assessment.factory_bug_signature,
                diagnosis=assessment.plain_english_diagnosis,
                action=assessment.plain_english_action,
                prior_self_heals=prior_heals,
                max_self_heals=self_heal_cfg.max_heals_per_issue,
            )
            if assessment.heal_action in {"retry_requeue", "invalidate_plan_and_requeue"}:
                if assessment.heal_action == "invalidate_plan_and_requeue":
                    invalidate_cached_plan(
                        ctx.config.plan_cache_dir,
                        target_repo=ctx.config.target_repo,
                        issue_number=ctx.issue.number,
                    )
                requeue_status = (
                    StatusLabel.CHANGES_REQUESTED
                    if (ctx.existing_pr is not None or state.get("pr_number") is not None)
                    else StatusLabel.READY
                )
                ctx.github.add_issue_comment(
                    ctx.issue.number,
                    "\n".join(
                        [
                            SELF_HEAL_COMMENT_MARKER,
                            "### VibeFab Self-Heal — Automatic Recovery Queued",
                            f"- **Diagnosis:** {assessment.plain_english_diagnosis}",
                            f"- **Action:** {assessment.plain_english_action}",
                            f"- **Attempt:** {prior_heals + 1}/{self_heal_cfg.max_heals_per_issue}",
                        ]
                    ),
                )
                ctx.github.set_status_label(ctx.issue.number, requeue_status)
                _update_issue_status(
                    ctx,
                    run_id=state["run_id"],
                    stage=stage_name,
                    status=requeue_status,
                    rework_cycles=state.get("rework_cycles", 0),
                    detail=f"Self-heal ({assessment.bucket}): {assessment.plain_english_action}",
                )
                return {
                    "final_status": requeue_status.value,
                    "current_stage": stage_name,
                    "escalation_reason": (
                        f"Self-healing ({assessment.bucket}): {assessment.plain_english_action}"
                    ),
                }
            short_reason, formatted_detail = format_needs_human_summary(assessment, raw_reason)
        else:
            short_reason = raw_reason
            formatted_detail = f"**Escalation Diagnostic:**\n{raw_reason}"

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
                        pushed_wip = _try_push_checkpoint(ctx, label="escalation-wip")
                        if pushed_wip:
                            wip_notes.append(
                                f"WIP changes checkpointed and pushed to `origin/{ctx.handle.branch_name}` "
                                "(also preserved locally and saved to the run diff artifact)."
                            )
                        else:
                            wip_notes.append(
                                f"WIP changes checkpointed on local branch `{ctx.handle.branch_name}` "
                                "(preserved across worktree cleanup) and saved to the run diff artifact."
                            )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to checkpoint WIP commit on escalation: %s", exc)

        detail = formatted_detail
        if wip_notes:
            detail += "\n\n" + "\n".join(f"- {note}" for note in wip_notes)

        ctx.github.set_status_label(ctx.issue.number, StatusLabel.NEEDS_HUMAN)
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage=stage_name,
            status=StatusLabel.NEEDS_HUMAN,
            rework_cycles=state.get("rework_cycles", 0),
            detail=detail,
        )
        return {
            "final_status": StatusLabel.NEEDS_HUMAN.value,
            "current_stage": "needs_human",
            "escalation_reason": short_reason,
        }

    def node_merge(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        rework_cycles = state.get("rework_cycles", 0)
        pr_number = state.get("pr_number")
        pr_url = state.get("pr_url") or ""

        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="merge",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=rework_cycles,
            pr_url=pr_url,
            detail="Evaluating Pre-Merge Complexity & Risk Router...",
        )

        # Refresh issue & PR so prior rejection counts and PR body/comments are up to date.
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
            reason = "Merge gate skipped: could not locate open Pull Request."
            ctx.github.set_status_label(ctx.issue.number, StatusLabel.READY_FOR_MERGE)
            return {
                "step_counter": step,
                "current_stage": "merge",
                "final_status": StatusLabel.READY_FOR_MERGE.value,
                "external_uat_reason": reason,
            }

        qa_out = (
            QATestOutput.model_validate(state["qa_output"])
            if state.get("qa_output")
            else None
        )
        arch_out = (
            ArchitectOutput.model_validate(state["architect_output"])
            if state.get("architect_output")
            else None
        )
        review_bundle = (
            SpecialistReviewBundle.model_validate(state["review_bundle"])
            if state.get("review_bundle")
            else None
        )
        changed_files = ctx.workspace.get_changed_files(ctx.handle)
        diff_text = ctx.workspace.get_diff(ctx.handle, against_base=True)
        integrity_report = (
            qa_out.integrity_report
            if (qa_out is not None and qa_out.integrity_report is not None)
            else run_diff_integrity_guards(
                diff_text,
                conformance_suites=ctx.target_config.conformance_suites,
                ban_production_stubs=ctx.target_config.ban_production_stubs,
                worktree_path=ctx.handle.worktree_path,
            )
        )
        prior_rejections = count_prior_uat_rejections(fresh_issue, pr)
        merge_round = prior_rejections + 1
        used_fallback_unblock = bool(state.get("fallback_attempts", 0) > 0)

        pre_merge = evaluate_pre_merge_route(
            config=ctx.config,
            target_config=ctx.target_config,
            issue=fresh_issue,
            metadata=ctx.metadata,
            changed_files=changed_files,
            diff_text=diff_text,
            architect_output=arch_out,
            integrity_report=integrity_report,
            qa_command_evidence=(qa_out.command_evidence if qa_out is not None else None),
            rework_cycles=rework_cycles,
            used_fallback_unblock=used_fallback_unblock,
            merge_round=merge_round,
            provider_override=ctx.uat_provider_name,
            cli_model=ctx.uat_model,
            cli_effort=ctx.uat_effort,
        )
        plan_route_obj = (
            PlanRouteDecision.model_validate(state["plan_route"])
            if state.get("plan_route")
            else None
        )
        pre_build_obj = (
            PreBuildRouteDecision.model_validate(state["pre_build_route"])
            if state.get("pre_build_route")
            else None
        )
        try:
            ctx.audit.save_router_decisions(
                state["run_id"],
                RunRouterDecisions(
                    plan=plan_route_obj,
                    pre_build=pre_build_obj,
                    pre_merge=pre_merge,
                ),
            )
        except Exception as save_exc:  # noqa: BLE001
            logger.debug("Could not persist pre_merge router decision: %s", save_exc)
        _emit_event(
            ctx,
            "router_decision",
            run_id=state["run_id"],
            issue_number=ctx.issue.number,
            phase="pre_merge",
            decision=pre_merge.model_dump(),
        )
        logger.info(
            "=== Pre-Merge Router: route=%s tier=%s risk=%s score=%d consolidated_adv=%s (%s) ===",
            pre_merge.route,
            pre_merge.frontier_tier,
            pre_merge.risk_level,
            pre_merge.complexity_score,
            pre_merge.consolidated_adversarial_security,
            "; ".join(pre_merge.reasons[:2]),
        )

        if pre_merge.route == "local_auto_merge":
            outcome = execute_local_auto_merge(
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
                pre_merge_decision=pre_merge,
                qa_command_evidence=(qa_out.command_evidence if qa_out is not None else None),
                coordinator=ctx.coordinator,
                in_flight_issues_provider=ctx.in_flight_issues_provider,
            )
        else:
            adv_paths_hit = (
                list(review_bundle.routing.adversarial_security_paths_hit)
                if review_bundle is not None
                else []
            )
            adv_reasons = (
                list(review_bundle.routing.adversarial_security_reasons)
                if review_bundle is not None
                else list(pre_merge.reasons)
            )
            verified_head_sha = _git_head_sha(ctx.handle.worktree_path)
            sandbox_services = (
                list(ctx.sandbox_config.active_service_names)
                if ctx.sandbox_config is not None
                else list(ctx.handle.sandbox_services)
            )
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
                qa_command_evidence=(qa_out.command_evidence if qa_out is not None else None),
                pre_merge_decision=pre_merge,
                adversarial_security_paths_hit=adv_paths_hit,
                adversarial_security_reasons=adv_reasons,
                verified_head_sha=verified_head_sha,
                sandbox_services=sandbox_services,
                parent_story_context=ctx.parent_story_context,
                extra_merge_rounds=(
                    1
                    if (
                        state.get("self_heal_recovery_active")
                        and ctx.config.self_heal.allow_extra_merge_recovery_round
                    )
                    else 0
                ),
                on_event=_role_event_forwarder(ctx, state["run_id"]),
                coordinator=ctx.coordinator,
                in_flight_issues_provider=ctx.in_flight_issues_provider,
            )

        if outcome.result is not None:
            ctx.budget.usage = ctx.budget.usage.add(outcome.result.usage)

        if not outcome.skipped:
            if outcome.local_auto_merged or pre_merge.route == "local_auto_merge":
                model_label = "deterministic-local-auto-merge"
            elif outcome.result is not None:
                model_label = (
                    f"{outcome.result.provider}/{outcome.result.model} ({outcome.result.effort})"
                )
            elif outcome.settings is not None:
                model_label = (
                    f"{outcome.settings.provider}/{outcome.settings.model} ({outcome.settings.effort})"
                )
            else:
                model_label = "merge"
            _emit_event(
                ctx,
                "stage_completed",
                run_id=state["run_id"],
                issue_number=ctx.issue.number,
                role=RoleName.MERGE.value,
                stage=RoleName.MERGE.value,
                model=model_label,
                iteration=step,
                decision=outcome.decision,
                rework_cycles=rework_cycles,
                usage=(outcome.result.usage.model_dump() if outcome.result else {}),
                total_usage=ctx.budget.usage.model_dump(),
                summary=outcome.reason,
            )

        if (
            outcome.final_status == StatusLabel.NEEDS_HUMAN
            and ctx.config.self_heal.enabled
            and not state.get("self_heal_recovery_active")
        ):
            prior_heals = _count_prior_self_heals(fresh_issue, pr)
            frontier_builds_today = ctx.audit.count_frontier_build_escapes_since(
                hours=24,
                target_repo=ctx.config.target_repo,
            )
            assessment = assess_failure_for_self_heal(
                reason=outcome.reason,
                stage="merge",
                is_rework=True,
                has_existing_pr=True,
                prior_self_heals=prior_heals,
                max_self_heals=ctx.config.self_heal.max_heals_per_issue,
                frontier_builds_today=frontier_builds_today,
                max_frontier_builds_per_day=ctx.config.router.max_frontier_builds_per_day,
                fallback_enabled=ctx.config.fallback.enabled,
                allow_frontier_assist_recovery=ctx.config.self_heal.allow_frontier_assist_recovery,
                auto_invalidate_plan_cache=ctx.config.self_heal.auto_invalidate_plan_cache,
            )
            _emit_event(
                ctx,
                "self_heal_assessed",
                run_id=state["run_id"],
                issue_number=ctx.issue.number,
                bucket=assessment.bucket,
                heal_action=assessment.heal_action,
                suspected_factory_bug=assessment.suspected_factory_bug,
                factory_bug_signature=assessment.factory_bug_signature,
                diagnosis=assessment.plain_english_diagnosis,
                action=assessment.plain_english_action,
                prior_self_heals=prior_heals,
                max_self_heals=ctx.config.self_heal.max_heals_per_issue,
            )
            if assessment.heal_action == "frontier_assist_recovery":
                logger.info(
                    "=== Self-Heal Recovery (issue #%d): handing final Merge findings to Frontier assist ===",
                    ctx.issue.number,
                )
                ctx.github.add_issue_comment(
                    ctx.issue.number,
                    "\n".join(
                        [
                            SELF_HEAL_COMMENT_MARKER,
                            "### VibeFab Self-Heal — Bounded Frontier Assist Recovery",
                            f"- **Diagnosis:** {assessment.plain_english_diagnosis}",
                            f"- **Action:** {assessment.plain_english_action}",
                            f"- **Attempt:** {prior_heals + 1}/{ctx.config.self_heal.max_heals_per_issue}",
                        ]
                    ),
                )
                ctx.github.set_status_label(ctx.issue.number, StatusLabel.IN_PROGRESS)
                return {
                    "step_counter": step,
                    "current_stage": "merge",
                    "trigger_fallback_unblock": True,
                    "self_heal_recovery_active": True,
                    "fallback_reason": assessment.plain_english_action,
                    "rework_feedback": outcome.reason,
                    "pre_merge_route": pre_merge.model_dump(),
                }

        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="merge",
            status=outcome.final_status,
            rework_cycles=rework_cycles,
            pr_url=pr_url,
            detail=outcome.reason,
        )
        return {
            "step_counter": step,
            "current_stage": "merge",
            "final_status": outcome.final_status.value,
            "external_uat_reason": outcome.reason,
            "pre_merge_route": pre_merge.model_dump(),
        }

    def node_rescope(state: FactoryGraphState) -> FactoryGraphState:
        step = state.get("step_counter", 0) + 1
        po_raw = state.get("po_output") or {}
        arch_raw = state.get("architect_output") or {}
        scope_issues = list(
            dict.fromkeys(
                list(po_raw.get("scope_issues") or [])
                + list(arch_raw.get("scope_issues") or [])
                + list(state.get("plan_scope_issues") or [])
            )
        )
        suggested_splits = list(
            dict.fromkeys(
                list(po_raw.get("suggested_splits") or [])
                + list(arch_raw.get("suggested_splits") or [])
            )
        )
        base_reason = (
            state.get("rescope_reason")
            or ("; ".join(scope_issues) if scope_issues else "")
            or "Issue rejected by Spec Scope Check; needs decomposition into smaller stories."
        )

        if not (ctx.config.rescope.enabled and ctx.config.rescope.run_inline):
            detail_lines = [f"**Scope Check Rejected:** {base_reason}"]
            if scope_issues:
                detail_lines.append("**Scope Issues:**")
                detail_lines.extend(f"- {item}" for item in scope_issues)
            if suggested_splits:
                detail_lines.append("**Suggested Atomic Splits:**")
                detail_lines.extend(f"- {item}" for item in suggested_splits)
            detail_lines.append(
                f"\n_Run `vibefab rescope --issue {ctx.issue.number}` (or enable `rescope.enabled: true` in `vibefab.yml`) to decompose automatically._"
            )
            ctx.github.set_status_label(ctx.issue.number, StatusLabel.NEEDS_RESCOPE)
            _update_issue_status(
                ctx,
                run_id=state["run_id"],
                stage="rescope",
                status=StatusLabel.NEEDS_RESCOPE,
                rework_cycles=state.get("rework_cycles", 0),
                detail="\n".join(detail_lines),
            )
            return {
                "step_counter": step,
                "current_stage": "rescope",
                "final_status": StatusLabel.NEEDS_RESCOPE.value,
                "rescope_reason": base_reason,
            }

        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="rescope",
            status=StatusLabel.IN_PROGRESS,
            rework_cycles=state.get("rework_cycles", 0),
            detail="Handing oversized issue to extensible Rescoper for atomic decomposition...",
        )
        rescope_model = str(state.get("router_rescope_model") or "").strip() or None
        rescope_effort = str(state.get("router_rescope_effort") or "").strip() or None
        outcome = execute_rescope(
            config=ctx.config,
            target_config=ctx.target_config,
            github=ctx.github,
            worktree_path=ctx.handle.worktree_path,
            audit=ctx.audit,
            issue=ctx.issue,
            metadata=ctx.metadata,
            run_id=state["run_id"],
            iteration=step,
            scope_issues=scope_issues,
            suggested_splits=suggested_splits,
            registry=ctx.rescope_registry,
            provider_override=ctx.rescope_provider,
            cli_model=rescope_model,
            cli_effort=rescope_effort,
            on_event=_role_event_forwarder(ctx, state["run_id"]),
        )
        if outcome.result is not None:
            ctx.budget.usage = ctx.budget.usage.add(outcome.result.usage)

        model_label = (
            f"{outcome.result.provider}/{outcome.result.model} ({outcome.result.effort})"
            if outcome.result is not None
            else (
                f"{outcome.settings.provider}/{outcome.settings.model} ({outcome.settings.effort})"
                if outcome.settings is not None
                else "rescoper"
            )
        )
        _emit_event(
            ctx,
            "stage_completed",
            run_id=state["run_id"],
            issue_number=ctx.issue.number,
            role=RoleName.RESCOPER.value,
            stage=RoleName.RESCOPER.value,
            model=model_label,
            iteration=step,
            decision=outcome.decision,
            rework_cycles=state.get("rework_cycles", 0),
            usage=(outcome.result.usage.model_dump() if outcome.result else {}),
            total_usage=ctx.budget.usage.model_dump(),
            summary=outcome.reason,
        )
        _update_issue_status(
            ctx,
            run_id=state["run_id"],
            stage="rescope",
            status=outcome.final_status,
            rework_cycles=state.get("rework_cycles", 0),
            detail=outcome.reason,
        )
        return {
            "step_counter": step,
            "current_stage": "rescope",
            "final_status": outcome.final_status.value,
            "rescope_reason": outcome.reason,
        }

    def _guard_pause_and_cancel(
        stage_name: str,
        fn: Callable[[FactoryGraphState], FactoryGraphState],
    ) -> Any:
        def _wrapped(state: FactoryGraphState) -> FactoryGraphState:
            check_pause_or_cancel(
                stage=stage_name,
                detail=f"Paused before {stage_name.replace('_', ' ')} stage",
                pause_controller=ctx.pause_controller,
                cancel_event=ctx.cancel_event,
                run_id=state.get("run_id"),
                issue_number=ctx.issue.number,
                budget=ctx.budget,
                on_event=ctx.on_event,
            )
            return fn(state)

        return _wrapped

    # Register nodes (Spec -> ResolveConflicts -> Plan -> Build -> Test -> Review -> Accept -> Publish -> Merge)
    graph.add_node("spec", _guard_pause_and_cancel("spec", node_spec))
    graph.add_node(
        "resolve_conflicts", _guard_pause_and_cancel("resolve_conflicts", node_resolve_conflicts)
    )
    graph.add_node("plan", _guard_pause_and_cancel("plan", node_plan))
    graph.add_node("build", _guard_pause_and_cancel("build", node_build))
    graph.add_node("test", _guard_pause_and_cancel("test", node_test))
    graph.add_node("review", _guard_pause_and_cancel("review", node_review))
    graph.add_node("accept", _guard_pause_and_cancel("accept", node_accept))
    graph.add_node("rework_router", _guard_pause_and_cancel("rework_router", node_rework_router))
    graph.add_node(
        "fallback_unblock", _guard_pause_and_cancel("fallback_unblock", node_fallback_unblock)
    )
    graph.add_node("publish", _guard_pause_and_cancel("publish", node_publish))
    graph.add_node("merge", _guard_pause_and_cancel("merge", node_merge))
    graph.add_node("rescope", _guard_pause_and_cancel("rescope", node_rescope))
    graph.add_node("mark_blocked", _guard_pause_and_cancel("mark_blocked", node_mark_blocked))
    graph.add_node(
        "mark_needs_human", _guard_pause_and_cancel("mark_needs_human", node_mark_needs_human)
    )

    # Conditional edges
    def route_entry(state: FactoryGraphState) -> str:
        if state.get("is_rework"):
            _emit_event(
                ctx,
                "stage_skipped",
                run_id=state["run_id"],
                issue_number=ctx.issue.number,
                stages=["spec"],
                reason="Rework run: re-entering at Plan on existing PR branch; skipping Spec.",
                rework_cycles=state.get("rework_cycles", 0),
            )
            if ctx.handle.conflict_info is not None and ctx.handle.conflict_info.has_conflicts:
                return "resolve_conflicts"
            return "plan"
        return "spec"

    def route_after_resolve_conflicts(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        return "plan"

    def route_after_spec(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        decision = (state.get("po_output") or {}).get("decision")
        if decision == "blocked":
            return "mark_blocked"
        if decision == "needs_rescope":
            return "rescope"
        return "plan"

    def route_after_plan(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        plan_decision = (state.get("architect_output") or {}).get("decision")
        if plan_decision == "blocked":
            return "mark_blocked"
        if plan_decision == "needs_rescope" or state.get("plan_scope_issues"):
            return "rescope"
        if state.get("trigger_fallback_unblock"):
            return "fallback_unblock"
        return "build"

    def route_after_build(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        dev_out = state.get("developer_output") or {}
        if not dev_out.get("local_checks_passed", False):
            return "rework_router"
        return "test"

    def route_after_test(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        if (state.get("qa_output") or {}).get("decision") == "pass":
            if (
                ctx.config.router.enabled
                and ctx.config.router.skip_local_reviews_on_merge_rework
                and bool(state.get("is_rework", False))
                and ctx.existing_pr is not None
                and _inline_merge_gate_enabled()
                and count_prior_uat_rejections(ctx.issue, ctx.existing_pr) >= 1
            ):
                logger.info(
                    "=== Fast Rework Track: Test & Integrity passed on Merge rework (issue #%d) "
                    "— skipping redundant local Review/Accept -> Publish -> Merge ===",
                    ctx.issue.number,
                )
                _emit_event(
                    ctx,
                    "stage_skipped",
                    run_id=state["run_id"],
                    issue_number=ctx.issue.number,
                    stages=["review", "accept"],
                    reason=(
                        "Fast Rework Track: deterministic Test passed on Merge rework — "
                        "skipping redundant local Review and Accept."
                    ),
                    rework_cycles=state.get("rework_cycles", 0),
                )
                return "publish"
            if (
                ctx.config.router.enabled
                and ctx.config.router.skip_local_reviews_after_frontier_build
                and int(state.get("fallback_attempts", 0) or 0) > 0
                and _inline_merge_gate_enabled()
            ):
                logger.info(
                    "=== Frontier Build Track: Frontier Assist built & deterministic Test passed "
                    "(issue #%d) — skipping redundant local Review/Accept -> Publish -> Merge ===",
                    ctx.issue.number,
                )
                _emit_event(
                    ctx,
                    "stage_skipped",
                    run_id=state["run_id"],
                    issue_number=ctx.issue.number,
                    stages=["review", "accept"],
                    reason=(
                        "Frontier Build Track: Frontier Assist built and deterministic Test "
                        "passed — skipping redundant local Review and Accept."
                    ),
                    rework_cycles=state.get("rework_cycles", 0),
                )
                return "publish"
            return "review"
        return "rework_router"

    def route_after_review(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        if (state.get("review_bundle") or {}).get("decision") == "approve":
            return "accept"
        return "rework_router"

    def route_after_accept(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        if (state.get("uat_output") or {}).get("decision") == "accept":
            return "publish"
        return "rework_router"

    def route_after_rework(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        if state.get("trigger_fallback_unblock"):
            return "fallback_unblock"
        return "build"

    def route_after_fallback_unblock(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        return "test"

    def route_after_publish(state: FactoryGraphState) -> str:
        if state.get("escalation_reason"):
            return "mark_needs_human"
        if _inline_merge_gate_enabled():
            return "merge"
        return END

    def route_after_merge(state: FactoryGraphState) -> str:
        if state.get("trigger_fallback_unblock"):
            return "fallback_unblock"
        return END

    graph.add_conditional_edges(START, route_entry, ["spec", "resolve_conflicts", "plan"])
    graph.add_conditional_edges(
        "resolve_conflicts",
        route_after_resolve_conflicts,
        ["plan", "mark_needs_human"],
    )
    graph.add_conditional_edges(
        "spec", route_after_spec, ["plan", "rescope", "mark_blocked", "mark_needs_human"]
    )
    graph.add_conditional_edges(
        "plan",
        route_after_plan,
        ["build", "fallback_unblock", "rescope", "mark_blocked", "mark_needs_human"],
    )
    graph.add_conditional_edges(
        "build", route_after_build, ["test", "rework_router", "mark_needs_human"]
    )
    graph.add_conditional_edges(
        "test",
        route_after_test,
        ["review", "publish", "rework_router", "mark_needs_human"],
    )
    graph.add_conditional_edges(
        "review",
        route_after_review,
        ["accept", "rework_router", "mark_needs_human"],
    )
    graph.add_conditional_edges(
        "accept", route_after_accept, ["publish", "rework_router", "mark_needs_human"]
    )
    graph.add_conditional_edges(
        "rework_router",
        route_after_rework,
        ["build", "fallback_unblock", "mark_needs_human"],
    )
    graph.add_conditional_edges(
        "fallback_unblock",
        route_after_fallback_unblock,
        ["test", "mark_needs_human"],
    )
    graph.add_conditional_edges(
        "publish", route_after_publish, ["merge", "mark_needs_human", END]
    )
    graph.add_conditional_edges(
        "merge", route_after_merge, ["fallback_unblock", END]
    )
    graph.add_edge("rescope", END)
    graph.add_edge("mark_blocked", END)
    graph.add_edge("mark_needs_human", END)

    return graph


def execute_issue_pipeline(ctx: PipelineContext, run_id: str) -> RunSummary:
    """Compile and execute the LangGraph workflow with durable SQLite checkpoints."""
    started_at = datetime.now(UTC).isoformat()
    sandbox_backend = (
        ctx.sandbox_config.backend
        if ctx.sandbox_config is not None
        else (ctx.handle.sandbox_backend or "worktree")
    )
    sandbox_services = (
        list(ctx.sandbox_config.active_service_names)
        if ctx.sandbox_config is not None
        else list(ctx.handle.sandbox_services)
    )
    ctx.config.checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)
    resuming_existing_audit = False
    if ctx.resume_from_checkpoint:
        try:
            existing_run = ctx.audit.get_run(run_id)
            if existing_run is not None:
                started_at = existing_run.started_at or started_at
                resuming_existing_audit = True
        except Exception:  # noqa: BLE001
            resuming_existing_audit = False
    if not resuming_existing_audit:
        ctx.audit.start_run(
            run_id=run_id,
            issue_number=ctx.issue.number,
            issue_title=ctx.issue.title,
            is_rework=ctx.handle.is_rework,
            branch_name=ctx.handle.branch_name,
            target_repo=ctx.config.target_repo,
            sandbox_backend=sandbox_backend,
            sandbox_services=sandbox_services,
        )
    ctx.github.set_status_label(ctx.issue.number, StatusLabel.IN_PROGRESS)
    split_from = parse_split_from(ctx.issue)
    parent_followup = is_parent_acceptance_followup(ctx.issue)
    try:
        prior_runs = ctx.audit.list_runs_for_issue_chronological(
            ctx.issue.number,
            limit=50,
            target_repo=ctx.config.target_repo,
        )
        prior_run_count = sum(1 for r in prior_runs if r.run_id != run_id)
    except Exception:  # noqa: BLE001
        prior_run_count = 0
    rework_reason_summary, rework_reason_detail, rework_source = (
        _extract_rework_context_with_source(ctx.issue, ctx.existing_pr)
        if ctx.handle.is_rework
        else ("", "", "")
    )
    _emit_event(
        ctx,
        "run_started",
        run_id=run_id,
        target_repo=ctx.config.target_repo,
        issue_number=ctx.issue.number,
        issue_title=ctx.issue.title,
        is_rework=ctx.handle.is_rework,
        resumed=bool(ctx.resume_from_checkpoint),
        existing_pr_number=(ctx.existing_pr.number if ctx.existing_pr is not None else None),
        split_from=split_from,
        is_parent_acceptance_followup=parent_followup,
        prior_run_count=prior_run_count,
        rework_source=rework_source,
        rework_reason_summary=rework_reason_summary,
        rework_reason_detail=rework_reason_detail,
        branch_name=ctx.handle.branch_name,
        sandbox_backend=sandbox_backend,
        sandbox_services=sandbox_services,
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
        "conflicts_resolved": False,
        "rework_cycles": 0,
        "dev_retry_cycles": 0,
        "consecutive_plateau_retries": 0,
        "stagnant_cycles": 0,
        "furthest_stage_rank": 0,
        "last_diff_fingerprint": "",
        "last_failure_fingerprint": "",
        "seen_failure_keys": [],
        "step_counter": 0,
        "current_stage": "init",
        "rework_feedback": "",
        "last_rejecting_gate": "",
        "completed_build_step_ids": [],
        "active_build_step_id": "",
        "last_failed_build_step_id": "",
        "external_uat_reason": "",
        "rescope_reason": "",
        "blocked_reason": "",
        "missing_prerequisites": [],
        "escalation_reason": "",
        "sandbox_tooling_gaps": [],
    }

    builder = _build_graph(ctx)
    cancelled = False
    cancel_reason = ""
    final_state: FactoryGraphState = initial_state
    with (
        run_log_context(run_id=run_id, issue_number=ctx.issue.number),
        run_execution_control(
            run_id=run_id,
            issue_number=ctx.issue.number,
            pause_controller=ctx.pause_controller,
            cancel_event=ctx.cancel_event,
            budget=ctx.budget,
            on_event=ctx.on_event,
            checkpoint_saver=ctx.checkpoint_saver,
            resume_checkpoint=ctx.resume_checkpoint,
        ),
    ):
        checkpoint_conn = sqlite3.connect(
            str(ctx.config.checkpoint_db_path),
            timeout=15.0,
            check_same_thread=False,
        )
        try:
            try:
                checkpoint_conn.execute("PRAGMA busy_timeout=15000")
                checkpoint_conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            checkpointer = SqliteSaver(checkpoint_conn)
            compiled = builder.compile(checkpointer=checkpointer)
            graph_config: dict[str, Any] = {
                "configurable": {"thread_id": run_id},
                "recursion_limit": 200,
            }
            graph_input: FactoryGraphState | None = initial_state
            if ctx.resume_from_checkpoint:
                try:
                    existing_cp = compiled.get_state(cast(Any, graph_config))
                    if existing_cp is not None and existing_cp.values and existing_cp.next:
                        logger.info(
                            "Resuming issue #%d (%s) from LangGraph SQLite checkpoint at next=%s",
                            ctx.issue.number,
                            run_id,
                            existing_cp.next,
                        )
                        graph_input = None
                except Exception as cp_exc:  # noqa: BLE001
                    logger.warning(
                        "Could not load LangGraph checkpoint for %s (%s); starting graph from initial state.",
                        run_id,
                        cp_exc,
                    )
            try:
                final_state = cast(
                    FactoryGraphState,
                    compiled.invoke(
                        graph_input,
                        config=cast(Any, graph_config),
                    ),
                )
            except RunSuspendedError:
                logger.info(
                    "Issue #%d (%s) suspended cleanly at durable pause checkpoint for server restart.",
                    ctx.issue.number,
                    run_id,
                )
                raise
            except RunCancelledError as exc:
                cancelled = True
                cancel_reason = str(exc) or f"Run {run_id} cancelled by user."
        finally:
            checkpoint_conn.close()

    if cancelled:
        restore_status = (
            StatusLabel.CHANGES_REQUESTED if ctx.handle.is_rework else StatusLabel.READY
        )
        try:
            ctx.github.set_status_label(ctx.issue.number, restore_status)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not restore status label on cancelled issue #%d: %s",
                ctx.issue.number,
                exc,
            )
        final_status = restore_status
        reason = cancel_reason
    else:
        final_status = StatusLabel.from_value(
            final_state.get("final_status") or StatusLabel.NEEDS_HUMAN.value
        )
        reason = (
            final_state.get("blocked_reason")
            or final_state.get("escalation_reason")
            or final_state.get("rescope_reason")
            or final_state.get("external_uat_reason")
            or ("Ready for Merge" if final_status == StatusLabel.READY_FOR_MERGE else "")
        )
    router_decisions: RunRouterDecisions | None = None
    plan_route_raw = final_state.get("plan_route")
    pre_build_raw = final_state.get("pre_build_route")
    pre_merge_raw = final_state.get("pre_merge_route")
    if plan_route_raw or pre_build_raw or pre_merge_raw:
        router_decisions = RunRouterDecisions(
            plan=(
                PlanRouteDecision.model_validate(plan_route_raw) if plan_route_raw else None
            ),
            pre_build=(
                PreBuildRouteDecision.model_validate(pre_build_raw) if pre_build_raw else None
            ),
            pre_merge=(
                PreMergeRouteDecision.model_validate(pre_merge_raw) if pre_merge_raw else None
            ),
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
        throughput=ctx.budget.throughput,
        reason=reason,
        sandbox_backend=sandbox_backend,
        sandbox_services=sandbox_services,
        sandbox_tooling_gaps=list(final_state.get("sandbox_tooling_gaps") or []),
        router_decisions=router_decisions,
        started_at=started_at,
        finished_at=datetime.now(UTC).isoformat(),
    )
    ctx.audit.finish_run(summary)
    _emit_event(
        ctx,
        "run_finished",
        run_id=run_id,
        issue_number=ctx.issue.number,
        cancelled=cancelled,
        summary=summary.model_dump(),
    )
    return summary
