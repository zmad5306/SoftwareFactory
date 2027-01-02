"""External UAT execution coordinator and deterministic GitHub contract enforcer."""

from __future__ import annotations

import contextlib
import logging
import re
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig, TargetRepoConfig
from vibefab.coordination import RepoCoordinator, default_coordinator
from vibefab.github_client import GitHubControlPlane, PRCIStatus
from vibefab.integrity import format_integrity_violations, run_diff_integrity_guards
from vibefab.models import (
    CommandEvidence,
    GitHubIssue,
    ParsedIssueMetadata,
    PreMergeRouteDecision,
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


_UAT_FINDINGS_META_RE = re.compile(r"<!--\s*vibefab-uat-findings:\s*total=(\d+)\b[^>]*-->")
_UAT_FINDING_BULLET_RE = re.compile(r"^\s*-\s+\*\*\[[^\]]+\]\*\*", re.MULTILINE)


def _extract_comment_finding_count(body: str) -> int | None:
    """Extract the number of Merge gate findings recorded in a prior rejection comment."""
    meta = _UAT_FINDINGS_META_RE.search(body or "")
    if meta is not None:
        return int(meta.group(1))
    section_marker = "#### Findings"
    idx = (body or "").find(section_marker)
    if idx < 0:
        return None
    rest = (body or "")[idx + len(section_marker) :]
    next_heading = re.search(r"\n####\s+", rest)
    section = rest[: next_heading.start()] if next_heading is not None else rest
    bullets = _UAT_FINDING_BULLET_RE.findall(section)
    return len(bullets) if bullets else None


def extract_prior_uat_finding_counts(
    issue: GitHubIssue,
    pr: PullRequestInfo | None,
) -> list[int | None]:
    """Return chronological finding counts for prior automated external UAT rejections."""
    comments: list[tuple[int, int, str]] = []
    seen_ids: set[int] = set()
    seq = 0
    for source_comments in (issue.comments, pr.comments if pr is not None else ()):
        for comment in source_comments:
            if comment.id in seen_ids:
                continue
            seen_ids.add(comment.id)
            if any(marker in comment.body for marker in UAT_REJECTION_MARKERS):
                comments.append((comment.id, seq, comment.body))
                seq += 1
    # Preserve chronological order when GitHub IDs are populated (>0); fall back to insertion order.
    if comments and all(cid > 0 for cid, _, _ in comments):
        comments.sort(key=lambda item: item[0])
    return [_extract_comment_finding_count(body) for _, _, body in comments]


def count_prior_uat_rejections(issue: GitHubIssue, pr: PullRequestInfo | None) -> int:
    """Count prior automated external UAT `request_changes` rounds on this issue/PR."""
    return len(extract_prior_uat_finding_counts(issue, pr))


def render_uat_pr_comment(
    result: ExternalUATRunResult,
    *,
    merged: bool,
    auto_merge_enabled: bool,
    escalated_reason: str = "",
    pre_merge_decision: PreMergeRouteDecision | None = None,
    convergence_note: str = "",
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
    ]
    if verdict.decision != "approve":
        lines.append(f"<!-- vibefab-uat-findings: total={len(verdict.findings)} -->")
    lines.extend(
        [
            f"### External UAT Verdict — **{badge}**",
            f"- **Provider / Model:** `{result.provider}` / `{result.model}` (effort: `{result.effort}`)",
            f"- **Skill:** {skill_desc}",
            f"- **Duration:** {result.duration_seconds:.1f}s",
        ]
    )
    if pre_merge_decision is not None:
        tier_suffix = (
            f"`{pre_merge_decision.frontier_tier}` + Consolidated Adversarial Security"
            if pre_merge_decision.consolidated_adversarial_security
            else f"`{pre_merge_decision.frontier_tier}`"
        )
        lines.append(
            f"- **Router:** `{pre_merge_decision.route}` (risk=`{pre_merge_decision.risk_level}`, "
            f"tier={tier_suffix}, complexity=`{pre_merge_decision.complexity_score}/100`)"
        )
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
        if convergence_note:
            lines.append(f"- **Convergence:** {convergence_note}")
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
    """Outcome of running external UAT (or local auto-merge) and enforcing the GitHub contract."""

    final_status: StatusLabel
    decision: str
    merged: bool = False
    skipped: bool = False
    local_auto_merged: bool = False
    reason: str = ""
    settings: ResolvedUATSettings | None = None
    result: ExternalUATRunResult | None = None


def render_local_auto_merge_pr_comment(
    decision: PreMergeRouteDecision,
    *,
    merged: bool,
    auto_merge_enabled: bool,
    qa_command_evidence: list[CommandEvidence] | None = None,
    escalated_reason: str = "",
) -> str:
    """Render a clean PR comment for an autonomous Local Auto-Merge (0 Frontier calls)."""
    lines = [
        UAT_COMMENT_MARKER,
        UAT_APPROVAL_MARKER,
        "### Autonomous Local Auto-Merge — **APPROVED (0 Frontier Calls)**",
        f"- **Router Decision:** `{decision.route}` (risk=`{decision.risk_level}`, complexity=`{decision.complexity_score}/100`)",
        f"- **Scope:** `{decision.diff_loc}` diff LOC across `{decision.changed_files_count}` file(s), `{decision.rework_cycles}` rework cycle(s)",
    ]
    if merged:
        lines.append("- **Action:** PR squash-merged automatically by VibeFab (deterministic local gate).")
    elif escalated_reason:
        lines.append(f"- **Action:** Escalated to `status:needs-human` ({escalated_reason}).")
    elif not auto_merge_enabled:
        lines.append("- **Action:** Approved locally (`auto_merge: false`; ready for manual merge).")

    if decision.reasons:
        lines.extend(["", "#### Router Audit Trail"])
        for r in decision.reasons:
            lines.append(f"- {r}")

    if qa_command_evidence:
        lines.extend(["", "#### Verified Local Checks"])
        for ev in qa_command_evidence:
            badge = "PASS" if ev.passed else "FAIL"
            lines.append(
                f"- `{ev.name}` (`{ev.command}`): **{badge}** (exit {ev.exit_code}, {ev.duration_seconds:.2f}s)"
            )

    return "\n".join(lines)


def _should_wait_for_pr_ci(ci_status: PRCIStatus) -> bool:
    """Return True when PR CI checks or mergeability are still in-flight."""
    if ci_status.state == "failed":
        return False
    if ci_status.state == "pending":
        return True
    mergeable_state = (ci_status.mergeable_state or "").strip().lower()
    if mergeable_state == "unknown":
        return True
    return mergeable_state == "blocked" and (
        bool(ci_status.pending_checks) or ci_status.state == "none"
    )


def _format_ci_check_bullets(ci_status: PRCIStatus, *, kind: str) -> list[str]:
    items = ci_status.failing_checks if kind == "failed" else ci_status.pending_checks
    lines: list[str] = []
    for item in items:
        suffix = f" ({item.conclusion})" if item.conclusion else ""
        if item.details_url:
            lines.append(f"- [{item.name}]({item.details_url}){suffix}")
        else:
            lines.append(f"- `{item.name}`{suffix}")
    return lines


@dataclass(frozen=True)
class _SerializedMergeResult:
    merged: bool
    merge_error: str = ""
    drift_rework_reason: str = ""
    drift_rework_details: str = ""
    synced_with_main: bool = False


_POST_PUSH_MERGEABILITY_BACKOFF_SECONDS: tuple[float, ...] = (1.0, 2.0, 3.0, 5.0, 5.0, 4.0)
_POST_PUSH_MERGEABILITY_MAX_WAIT_SECONDS: float = 20.0
_TRANSIENT_405_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (1.0, 2.0, 3.0, 5.0)
_TRANSIENT_405_RETRY_MAX_WAIT_SECONDS: float = 11.0
_MAX_TRANSIENT_MERGE_RETRIES: int = 2


@dataclass(frozen=True)
class _SyncBranchResult:
    drifted: bool
    pushed: bool = False
    failure: _SerializedMergeResult | None = None


def _is_merge_conflict_http_error(message: str) -> bool:
    low = (message or "").lower()
    return any(
        needle in low
        for needle in (
            "not mergeable",
            "merge conflict",
            "head branch was modified",
            "base branch was modified",
            "out of date",
            "status 405",
            "status 409",
            "405 method not allowed",
            "409 conflict",
        )
    )


def _describe_merge_exception(exc: Exception) -> tuple[bool, bool, str]:
    """Return `(is_conflict_or_405, hints_out_of_date, error_text)` for a `merge_pr` failure."""
    err_str = str(exc)
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    resp_text = ""
    if response is not None:
        try:
            resp_text = str(getattr(response, "text", "") or "")
        except Exception:  # noqa: BLE001
            resp_text = ""
    combined = f"{err_str} {resp_text}".strip()
    is_conflict = _is_merge_conflict_http_error(combined) or status_code in {405, 409}
    low = combined.lower()
    hints_out_of_date = any(
        needle in low
        for needle in (
            "out of date",
            "head branch was modified",
            "base branch was modified",
            "branch is behind",
        )
    )
    return is_conflict, hints_out_of_date, err_str


def _is_mergeability_pending(mergeable: bool | None, mergeable_state: str) -> bool:
    state = (mergeable_state or "").strip().lower()
    if mergeable is False and state != "unknown":
        return False
    return mergeable is None or state in {"unknown", ""}


def _is_mergeability_conflict(mergeable: bool | None, mergeable_state: str) -> bool:
    state = (mergeable_state or "").strip().lower()
    return (mergeable is False and state != "unknown") or state == "dirty"


def _fetch_pr_mergeability(
    github: GitHubControlPlane,
    pr_number: int,
) -> tuple[bool, bool | None, str]:
    """Fetch `(available, mergeable, mergeable_state)` from GitHub without raising."""
    get_mergeability_fn = getattr(github, "get_pr_mergeability", None)
    if not callable(get_mergeability_fn):
        return False, None, ""
    try:
        raw = get_mergeability_fn(pr_number)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to fetch GitHub mergeability for PR #%d (%s).",
            pr_number,
            exc,
        )
        return False, None, ""
    if not isinstance(raw, tuple) or len(raw) != 2:
        return False, None, ""
    raw_mergeable, raw_state = raw
    mergeable = bool(raw_mergeable) if isinstance(raw_mergeable, bool) else None
    mergeable_state = str(raw_state or "").strip().lower()
    return True, mergeable, mergeable_state


def _wait_for_pr_mergeability(
    github: GitHubControlPlane,
    pr_number: int,
    *,
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
    backoff_seconds: tuple[float, ...] = _POST_PUSH_MERGEABILITY_BACKOFF_SECONDS,
    max_wait_seconds: float = _POST_PUSH_MERGEABILITY_MAX_WAIT_SECONDS,
    sleep_before_first_poll: bool = False,
    initial_state: tuple[bool | None, str] | None = None,
    reason: str = "post-push",
) -> tuple[bool, bool | None, str]:
    """Poll `get_pr_mergeability` with short backoff while GitHub computes mergeability."""
    if not callable(getattr(github, "get_pr_mergeability", None)):
        return False, None, ""

    deadline = monotonic_fn() + max(0.0, max_wait_seconds)
    available = initial_state is not None
    mergeable: bool | None = initial_state[0] if initial_state is not None else None
    mergeable_state: str = (
        (initial_state[1] or "").strip().lower() if initial_state is not None else ""
    )

    if not sleep_before_first_poll:
        available, mergeable, mergeable_state = _fetch_pr_mergeability(github, pr_number)
        if not available:
            return False, None, ""
        if not _is_mergeability_pending(mergeable, mergeable_state):
            logger.info(
                "PR #%d mergeability ready (%s): mergeable=%s, mergeable_state=%s",
                pr_number,
                reason,
                mergeable,
                mergeable_state or "unknown",
            )
            return True, mergeable, mergeable_state
        logger.info(
            "PR #%d mergeability still computing (%s): mergeable=%s, mergeable_state=%s; "
            "polling with backoff.",
            pr_number,
            reason,
            mergeable,
            mergeable_state or "unknown",
        )

    for delay in backoff_seconds:
        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            break
        wait_s = min(delay, remaining)
        sleep_fn(wait_s)
        prev_mergeable, prev_state = mergeable, mergeable_state
        available, mergeable, mergeable_state = _fetch_pr_mergeability(github, pr_number)
        if not available:
            return False, None, ""
        if (mergeable, mergeable_state) != (prev_mergeable, prev_state):
            logger.info(
                "PR #%d mergeability transition (%s): (%s, %s) -> (%s, %s)",
                pr_number,
                reason,
                prev_mergeable,
                prev_state or "unknown",
                mergeable,
                mergeable_state or "unknown",
            )
        if not _is_mergeability_pending(mergeable, mergeable_state):
            return True, mergeable, mergeable_state

    logger.info(
        "PR #%d mergeability still pending after %s wait: mergeable=%s, mergeable_state=%s",
        pr_number,
        reason,
        mergeable,
        mergeable_state or "unknown",
    )
    return available, mergeable, mergeable_state


def _sync_verify_and_push(
    *,
    target_config: TargetRepoConfig,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    pr_number: int,
    reverify: bool,
    already_synced: bool = False,
) -> _SyncBranchResult:
    """Merge latest base branch into `handle`, run verification if configured, and push."""
    sync_fn = getattr(workspace, "sync_branch_with_base", None)
    if not callable(sync_fn):
        return _SyncBranchResult(drifted=False)

    try:
        drifted, clean, conflict_info = sync_fn(handle)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Main-drift sync check failed for PR #%d (%s); proceeding to GitHub merge check.",
            pr_number,
            exc,
        )
        return _SyncBranchResult(drifted=False)

    if drifted and not clean:
        conflict_files = (
            [f.path for f in conflict_info.conflicting_files]
            if conflict_info is not None
            and getattr(conflict_info, "conflicting_files", None)
            else []
        )
        files_desc = (
            ", ".join(f"`{p}`" for p in conflict_files[:10])
            if conflict_files
            else "one or more files"
        )
        return _SyncBranchResult(
            drifted=True,
            failure=_SerializedMergeResult(
                merged=False,
                drift_rework_reason=(
                    f"Branch drifted behind `{handle.base_branch}` after another PR merged "
                    f"and produced merge conflicts in {files_desc}."
                ),
                drift_rework_details=(
                    f"Conflicting files: {files_desc}\n"
                    "Routing back to `status:changes-requested` for autonomous conflict resolution."
                ),
                synced_with_main=already_synced,
            ),
        )

    if drifted and clean:
        if reverify:
            verification_steps = target_config.commands.ordered_verification_steps()
            for step_name, cmd in verification_steps:
                timeout_s = target_config.timeouts.command_seconds
                try:
                    ev = workspace.run_command(handle, cmd, timeout_seconds=timeout_s)
                except Exception as exc:  # noqa: BLE001
                    return _SyncBranchResult(
                        drifted=True,
                        failure=_SerializedMergeResult(
                            merged=False,
                            drift_rework_reason=(
                                f"Post-sync `{step_name}` check errored after merging latest "
                                f"`{handle.base_branch}`: {exc}"
                            ),
                            drift_rework_details=f"Command: `{cmd}`\nError: {exc}",
                            synced_with_main=True,
                        ),
                    )
                if ev.exit_code != 0:
                    tail = (ev.stderr or ev.stdout or "")[-1500:].strip()
                    return _SyncBranchResult(
                        drifted=True,
                        failure=_SerializedMergeResult(
                            merged=False,
                            drift_rework_reason=(
                                f"Post-sync `{step_name}` verification failed (exit {ev.exit_code}) "
                                f"after merging latest `{handle.base_branch}`."
                            ),
                            drift_rework_details=(
                                f"Command: `{cmd}`\n```\n{tail}\n```"
                                if tail
                                else f"Command: `{cmd}` exited with code {ev.exit_code}."
                            ),
                            synced_with_main=True,
                        ),
                    )
        try:
            workspace.push_branch(handle)
        except Exception as exc:  # noqa: BLE001
            return _SyncBranchResult(
                drifted=True,
                failure=_SerializedMergeResult(
                    merged=False,
                    drift_rework_reason=(
                        f"Failed to push synced branch `{handle.branch_name}` after merging "
                        f"latest `{handle.base_branch}`: {exc}"
                    ),
                    synced_with_main=True,
                ),
            )
        return _SyncBranchResult(drifted=True, pushed=True)

    return _SyncBranchResult(drifted=False)


def _run_secondary_sync(
    *,
    target_config: TargetRepoConfig,
    github: GitHubControlPlane,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    pr_number: int,
    reverify: bool,
    already_synced: bool,
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
) -> tuple[bool, bool, _SerializedMergeResult | None]:
    """Re-run `sync_branch_with_base` + verification + push + mergeability wait once inside `merge_lock`."""
    resync = _sync_verify_and_push(
        target_config=target_config,
        workspace=workspace,
        handle=handle,
        pr_number=pr_number,
        reverify=reverify,
        already_synced=already_synced,
    )
    synced = already_synced or resync.pushed
    if resync.failure is not None:
        return False, synced, resync.failure
    if not resync.pushed:
        return False, synced, None
    post_avail, post_m, post_state = _wait_for_pr_mergeability(
        github,
        pr_number,
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
        reason="post-resync",
    )
    if post_avail and _is_mergeability_conflict(post_m, post_state):
        logger.warning(
            "PR #%d became conflicting after secondary `%s` sync "
            "(mergeable=%s, mergeable_state=%s); routing to status:changes-requested.",
            pr_number,
            handle.base_branch,
            post_m,
            post_state or "unknown",
        )
        return (
            False,
            synced,
            _SerializedMergeResult(
                merged=False,
                drift_rework_reason=(
                    f"GitHub reported PR #{pr_number} as non-mergeable after secondary "
                    f"`{handle.base_branch}` sync (mergeable={post_m}, "
                    f"mergeable_state={post_state or 'unknown'})."
                ),
                drift_rework_details=(
                    "Routing back to `status:changes-requested` so VibeFab can resolve "
                    f"conflicts against `{handle.base_branch}` and re-verify."
                ),
                synced_with_main=synced,
            ),
        )
    return True, synced, None


def _merge_pr_serialized(
    *,
    config: FactoryConfig,
    target_config: TargetRepoConfig,
    github: GitHubControlPlane,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    pr: PullRequestInfo,
    settings: ResolvedUATSettings,
    coordinator: RepoCoordinator | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> _SerializedMergeResult:
    """Serialize PR merges per repo, handling `main` drift with clean sync + QA re-verification."""
    parallel_cfg = getattr(config, "parallel", None)
    serialize = bool(getattr(parallel_cfg, "serialize_merges", True))
    reverify = bool(getattr(parallel_cfg, "reverify_on_main_drift", True))
    coord = coordinator or default_coordinator()
    lock_ctx: Any = (
        coord.merge_lock(config.target_repo) if serialize else contextlib.nullcontext()
    )

    with lock_ctx:
        synced_with_main = False
        initial_sync = _sync_verify_and_push(
            target_config=target_config,
            workspace=workspace,
            handle=handle,
            pr_number=pr.number,
            reverify=reverify,
        )
        if initial_sync.failure is not None:
            return initial_sync.failure
        if initial_sync.pushed:
            synced_with_main = True
            _wait_for_pr_mergeability(
                github,
                pr.number,
                sleep_fn=sleep_fn,
                monotonic_fn=monotonic_fn,
                reason="post-push",
            )

        if (
            (pr.head_branch or "").startswith("vibefab/sandbox-fix-")
            or "<!-- vibefab-sandbox-fix-pr -->" in (pr.body or "")
        ):
            return _SerializedMergeResult(
                merged=False,
                merge_error=(
                    f"Refusing to auto-merge sandbox Dockerfile fix PR #{pr.number}: "
                    "sandbox Dockerfile PRs require explicit human review and merge."
                ),
                synced_with_main=synced_with_main,
            )

        transient_retries_used = 0
        secondary_sync_used = False

        while True:
            try:
                github.merge_pr(
                    pr.number,
                    merge_method=settings.merge_method,
                    commit_title=f"{pr.title} (#{pr.number})",
                    delete_branch=settings.delete_branch_on_merge,
                )
                return _SerializedMergeResult(merged=True, synced_with_main=synced_with_main)
            except Exception as exc:  # noqa: BLE001
                is_conflict_err, hints_out_of_date, err_str = _describe_merge_exception(exc)
                if not is_conflict_err:
                    return _SerializedMergeResult(
                        merged=False,
                        merge_error=err_str,
                        synced_with_main=synced_with_main,
                    )

                avail, mergeable, mergeable_state = _fetch_pr_mergeability(github, pr.number)
                logger.warning(
                    "GitHub rejected merge of PR #%d (%s); mergeability_available=%s, "
                    "mergeable=%s, mergeable_state=%s (transient_retries=%d/%d, secondary_sync=%s)",
                    pr.number,
                    err_str,
                    avail,
                    mergeable,
                    mergeable_state or "unknown",
                    transient_retries_used,
                    _MAX_TRANSIENT_MERGE_RETRIES,
                    secondary_sync_used,
                )

                if avail and _is_mergeability_conflict(mergeable, mergeable_state):
                    logger.warning(
                        "PR #%d confirmed non-mergeable conflict (mergeable=%s, "
                        "mergeable_state=%s); routing to status:changes-requested.",
                        pr.number,
                        mergeable,
                        mergeable_state or "unknown",
                    )
                    return _SerializedMergeResult(
                        merged=False,
                        drift_rework_reason=(
                            f"GitHub rejected merge of PR #{pr.number} due to branch drift/conflict: "
                            f"{err_str}"
                        ),
                        drift_rework_details=(
                            f"GitHub mergeability: mergeable=`{mergeable}`, "
                            f"mergeable_state=`{mergeable_state or 'unknown'}`.\n"
                            "Routing back to `status:changes-requested` so VibeFab can rebase/merge "
                            f"latest `{handle.base_branch}` and re-verify."
                        ),
                        synced_with_main=synced_with_main,
                    )

                if not secondary_sync_used and (
                    (avail and mergeable_state == "behind") or hints_out_of_date
                ):
                    secondary_sync_used = True
                    logger.info(
                        "PR #%d detected secondary `%s` drift (mergeable=%s, mergeable_state=%s); "
                        "re-running sync_branch_with_base() inside merge_lock.",
                        pr.number,
                        handle.base_branch,
                        mergeable,
                        mergeable_state or "unknown",
                    )
                    pushed, synced_with_main, failure = _run_secondary_sync(
                        target_config=target_config,
                        github=github,
                        workspace=workspace,
                        handle=handle,
                        pr_number=pr.number,
                        reverify=reverify,
                        already_synced=synced_with_main,
                        sleep_fn=sleep_fn,
                        monotonic_fn=monotonic_fn,
                    )
                    if failure is not None:
                        return failure
                    if pushed:
                        continue

                if avail and transient_retries_used < _MAX_TRANSIENT_MERGE_RETRIES:
                    if _is_mergeability_pending(mergeable, mergeable_state):
                        transient_retries_used += 1
                        logger.info(
                            "PR #%d mergeability is still %s/%s after 405; waiting before retry %d/%d.",
                            pr.number,
                            mergeable,
                            mergeable_state or "unknown",
                            transient_retries_used,
                            _MAX_TRANSIENT_MERGE_RETRIES,
                        )
                        wait_avail, waited_m, waited_state = _wait_for_pr_mergeability(
                            github,
                            pr.number,
                            sleep_fn=sleep_fn,
                            monotonic_fn=monotonic_fn,
                            backoff_seconds=_TRANSIENT_405_RETRY_BACKOFF_SECONDS,
                            max_wait_seconds=_TRANSIENT_405_RETRY_MAX_WAIT_SECONDS,
                            sleep_before_first_poll=True,
                            initial_state=(mergeable, mergeable_state),
                            reason=f"405-retry-{transient_retries_used}",
                        )
                        if wait_avail and _is_mergeability_conflict(waited_m, waited_state):
                            logger.warning(
                                "PR #%d settled to conflict during 405 retry wait "
                                "(mergeable=%s, mergeable_state=%s); routing to status:changes-requested.",
                                pr.number,
                                waited_m,
                                waited_state or "unknown",
                            )
                            return _SerializedMergeResult(
                                merged=False,
                                drift_rework_reason=(
                                    f"GitHub rejected merge of PR #{pr.number} due to branch "
                                    f"drift/conflict: {err_str}"
                                ),
                                drift_rework_details=(
                                    f"GitHub mergeability settled to mergeable=`{waited_m}`, "
                                    f"mergeable_state=`{waited_state or 'unknown'}`.\n"
                                    "Routing back to `status:changes-requested` so VibeFab can "
                                    f"rebase/merge latest `{handle.base_branch}` and re-verify."
                                ),
                                synced_with_main=synced_with_main,
                            )
                        if wait_avail and waited_state == "behind" and not secondary_sync_used:
                            secondary_sync_used = True
                            logger.info(
                                "PR #%d mergeability settled to `behind` during 405 retry wait; "
                                "re-running sync_branch_with_base() inside merge_lock.",
                                pr.number,
                            )
                            pushed, synced_with_main, failure = _run_secondary_sync(
                                target_config=target_config,
                                github=github,
                                workspace=workspace,
                                handle=handle,
                                pr_number=pr.number,
                                reverify=reverify,
                                already_synced=synced_with_main,
                                sleep_fn=sleep_fn,
                                monotonic_fn=monotonic_fn,
                            )
                            if failure is not None:
                                return failure
                        continue

                    if mergeable is True:
                        if not secondary_sync_used and transient_retries_used > 0:
                            secondary_sync_used = True
                            pushed, synced_with_main, failure = _run_secondary_sync(
                                target_config=target_config,
                                github=github,
                                workspace=workspace,
                                handle=handle,
                                pr_number=pr.number,
                                reverify=reverify,
                                already_synced=synced_with_main,
                                sleep_fn=sleep_fn,
                                monotonic_fn=monotonic_fn,
                            )
                            if failure is not None:
                                return failure
                            if pushed:
                                continue

                        transient_retries_used += 1
                        retry_delay = _TRANSIENT_405_RETRY_BACKOFF_SECONDS[
                            min(
                                transient_retries_used - 1,
                                len(_TRANSIENT_405_RETRY_BACKOFF_SECONDS) - 1,
                            )
                        ]
                        logger.info(
                            "PR #%d merge returned 405 while GitHub reports mergeable=True "
                            "(mergeable_state=%s); waiting %.1fs before retry %d/%d.",
                            pr.number,
                            mergeable_state or "unknown",
                            retry_delay,
                            transient_retries_used,
                            _MAX_TRANSIENT_MERGE_RETRIES,
                        )
                        sleep_fn(retry_delay)
                        continue

                if not secondary_sync_used:
                    secondary_sync_used = True
                    pushed, synced_with_main, failure = _run_secondary_sync(
                        target_config=target_config,
                        github=github,
                        workspace=workspace,
                        handle=handle,
                        pr_number=pr.number,
                        reverify=reverify,
                        already_synced=synced_with_main,
                        sleep_fn=sleep_fn,
                        monotonic_fn=monotonic_fn,
                    )
                    if failure is not None:
                        return failure
                    if pushed:
                        continue

                return _SerializedMergeResult(
                    merged=False,
                    drift_rework_reason=(
                        f"GitHub rejected merge of PR #{pr.number} due to branch drift/conflict: "
                        f"{err_str}"
                    ),
                    drift_rework_details=(
                        (
                            f"Last observed GitHub mergeability: mergeable=`{mergeable}`, "
                            f"mergeable_state=`{mergeable_state or 'unknown'}`.\n"
                            if avail
                            else ""
                        )
                        + "Routing back to `status:changes-requested` so VibeFab can rebase/merge "
                        f"latest `{handle.base_branch}` and re-verify."
                    ),
                    synced_with_main=synced_with_main,
                )


def execute_local_auto_merge(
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
    pre_merge_decision: PreMergeRouteDecision,
    qa_command_evidence: list[CommandEvidence] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    coordinator: RepoCoordinator | None = None,
    in_flight_issues_provider: Callable[[], Collection[int]] | None = None,
) -> ExternalUATExecutionOutcome:
    """Deterministically merge a clean low-risk PR locally with 0 Frontier calls."""
    settings = resolve_uat_settings(
        factory_uat=config.external_uat,
        target_config=target_config,
        issue_metadata=metadata,
        worktree_path=handle.worktree_path,
    )
    diff_text = workspace.get_diff(handle, against_base=True)
    integrity_report = run_diff_integrity_guards(
        diff_text,
        conformance_suites=target_config.conformance_suites,
        ban_production_stubs=target_config.ban_production_stubs,
        worktree_path=handle.worktree_path,
    )
    if not integrity_report.passed:
        # Fail closed: never locally auto-merge if deterministic integrity guards fail.
        violation_lines = "\n".join(
            f"- {line}" for line in format_integrity_violations(integrity_report)
        )
        reason = (
            f"Local Auto-Merge blocked by deterministic integrity guard "
            f"({integrity_report.summary})."
        )
        audit.record_role_event(
            run_id=run_id,
            role=RoleName.MERGE,
            model="deterministic-local-auto-merge",
            iteration=iteration,
            decision="request_changes",
            usage=TokenUsage(),
            transcript=[{"role": "system", "content": f"{reason}\n{violation_lines}"}],
            structured_output={
                "local_auto_merge": True,
                "decision": "request_changes",
                "summary": reason,
                "router_decision": pre_merge_decision.model_dump(),
                "integrity_report": integrity_report.model_dump(),
            },
        )
        github.add_pr_comment(
            pr.number,
            f"{UAT_COMMENT_MARKER}\n{UAT_REJECTION_MARKER}\n"
            f"### Local Auto-Merge Blocked — **CHANGES REQUESTED**\n{reason}\n\n{violation_lines}",
        )
        github.set_status_label(issue.number, StatusLabel.CHANGES_REQUESTED)
        return ExternalUATExecutionOutcome(
            final_status=StatusLabel.CHANGES_REQUESTED,
            decision="request_changes",
            merged=False,
            local_auto_merged=False,
            reason=reason,
            settings=settings,
        )

    # Wait briefly for in-flight GitHub CI checks before attempting to merge.
    ci_status: PRCIStatus | None = None
    get_ci_fn = getattr(github, "get_pr_ci_status", None)
    if settings.auto_merge and callable(get_ci_fn):
        wait_seconds = max(0, int(config.router.local_auto_merge_ci_wait_seconds))
        poll_interval = max(1, int(config.router.local_auto_merge_poll_interval_seconds))
        try:
            raw_ci = get_ci_fn(pr.number)
            if isinstance(raw_ci, PRCIStatus):
                ci_status = raw_ci
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not inspect GitHub CI status for PR #%d: %s", pr.number, exc)

        deadline = monotonic_fn() + wait_seconds
        while ci_status is not None and _should_wait_for_pr_ci(ci_status):
            remaining = deadline - monotonic_fn()
            if remaining <= 0:
                break
            pending_names = [c.name for c in ci_status.pending_checks]
            logger.info(
                "Local Auto-Merge waiting for pending GitHub CI on PR #%d "
                "(state=%s, mergeable_state=%s, pending=%s, remaining=%.0fs)...",
                pr.number,
                ci_status.state,
                ci_status.mergeable_state or "unknown",
                ", ".join(pending_names) if pending_names else "none",
                remaining,
            )
            sleep_fn(min(float(poll_interval), remaining))
            try:
                raw_ci = get_ci_fn(pr.number)
                if isinstance(raw_ci, PRCIStatus):
                    ci_status = raw_ci
                else:
                    break
            except Exception as exc:  # noqa: BLE001
                logger.debug("CI status poll failed for PR #%d: %s", pr.number, exc)
                break

        if ci_status is not None and ci_status.state == "failed":
            failing_bullets = _format_ci_check_bullets(ci_status, kind="failed")
            failing_names = ", ".join(c.name for c in ci_status.failing_checks) or "GitHub CI"
            reason = (
                f"Local Auto-Merge blocked: GitHub CI check(s) failed on PR #{pr.number} "
                f"({failing_names})."
            )
            details_block = "\n".join(failing_bullets) if failing_bullets else f"- {failing_names}"
            audit.record_role_event(
                run_id=run_id,
                role=RoleName.MERGE,
                model="deterministic-local-auto-merge",
                iteration=iteration,
                decision="request_changes",
                usage=TokenUsage(),
                transcript=[{"role": "system", "content": f"{reason}\n{details_block}"}],
                structured_output={
                    "local_auto_merge": True,
                    "decision": "request_changes",
                    "summary": reason,
                    "ci_status": ci_status.model_dump(),
                    "router_decision": pre_merge_decision.model_dump(),
                    "integrity_report": integrity_report.model_dump(),
                },
            )
            github.add_pr_comment(
                pr.number,
                f"{UAT_COMMENT_MARKER}\n{UAT_REJECTION_MARKER}\n"
                f"### Local Auto-Merge Blocked — **CHANGES REQUESTED (CI Failed)**\n"
                f"{reason}\n\n"
                f"#### Failing GitHub Checks\n{details_block}\n\n"
                "Transitioned issue to `status:changes-requested` for automatic local Build rework.",
            )
            github.set_status_label(issue.number, StatusLabel.CHANGES_REQUESTED)
            return ExternalUATExecutionOutcome(
                final_status=StatusLabel.CHANGES_REQUESTED,
                decision="request_changes",
                merged=False,
                local_auto_merged=False,
                reason=reason,
                settings=settings,
            )

        if ci_status is not None and _should_wait_for_pr_ci(ci_status):
            pending_bullets = _format_ci_check_bullets(ci_status, kind="pending")
            pending_summary = (
                ", ".join(c.name for c in ci_status.pending_checks)
                or f"mergeable_state={ci_status.mergeable_state or 'unknown'}"
            )
            reason = (
                f"Local Auto-Merge deferred: GitHub CI checks still pending on PR #{pr.number} "
                f"after waiting {wait_seconds}s ({pending_summary}). "
                "Leaving in `status:ready-for-merge` for the next poll."
            )
            details_block = (
                "\n".join(pending_bullets)
                if pending_bullets
                else f"- `mergeable_state`: `{ci_status.mergeable_state or 'unknown'}`"
            )
            audit.record_role_event(
                run_id=run_id,
                role=RoleName.MERGE,
                model="deterministic-local-auto-merge",
                iteration=iteration,
                decision="pending_ci",
                usage=TokenUsage(),
                transcript=[{"role": "system", "content": f"{reason}\n{details_block}"}],
                structured_output={
                    "local_auto_merge": True,
                    "decision": "pending_ci",
                    "summary": reason,
                    "merged": False,
                    "ci_status": ci_status.model_dump(),
                    "router_decision": pre_merge_decision.model_dump(),
                    "integrity_report": integrity_report.model_dump(),
                },
            )
            github.add_pr_comment(
                pr.number,
                f"{UAT_COMMENT_MARKER}\n"
                f"### Autonomous Local Auto-Merge — **WAITING FOR GITHUB CI**\n"
                f"{reason}\n\n"
                f"#### Pending Checks\n{details_block}",
            )
            github.set_status_label(issue.number, StatusLabel.READY_FOR_MERGE)
            return ExternalUATExecutionOutcome(
                final_status=StatusLabel.READY_FOR_MERGE,
                decision="pending_ci",
                merged=False,
                local_auto_merged=False,
                reason=reason,
                settings=settings,
            )

    merged = False
    merge_error = ""
    if settings.auto_merge:
        merge_res = _merge_pr_serialized(
            config=config,
            target_config=target_config,
            github=github,
            workspace=workspace,
            handle=handle,
            pr=pr,
            settings=settings,
            coordinator=coordinator,
            sleep_fn=sleep_fn,
            monotonic_fn=monotonic_fn,
        )
        if merge_res.drift_rework_reason:
            audit.record_role_event(
                run_id=run_id,
                role=RoleName.MERGE,
                model="deterministic-local-auto-merge",
                iteration=iteration,
                decision="request_changes",
                usage=TokenUsage(),
                transcript=[
                    {
                        "role": "system",
                        "content": f"{merge_res.drift_rework_reason}\n{merge_res.drift_rework_details}",
                    }
                ],
                structured_output={
                    "local_auto_merge": True,
                    "decision": "request_changes",
                    "summary": merge_res.drift_rework_reason,
                    "main_drift": True,
                    "router_decision": pre_merge_decision.model_dump(),
                },
            )
            github.add_pr_comment(
                pr.number,
                f"{UAT_COMMENT_MARKER}\n{UAT_REJECTION_MARKER}\n"
                f"### Local Auto-Merge Deferred — **CHANGES REQUESTED (Main Drift)**\n"
                f"{merge_res.drift_rework_reason}\n\n{merge_res.drift_rework_details}",
            )
            github.set_status_label(issue.number, StatusLabel.CHANGES_REQUESTED)
            return ExternalUATExecutionOutcome(
                final_status=StatusLabel.CHANGES_REQUESTED,
                decision="request_changes",
                merged=False,
                local_auto_merged=False,
                reason=merge_res.drift_rework_reason,
                settings=settings,
            )
        merged = merge_res.merged
        merge_error = merge_res.merge_error
        if merge_error:
            logger.error("Local auto-merge failed for PR #%d: %s", pr.number, merge_error)

    summary_text = (
        f"Autonomous Local Auto-Merge approved and merged PR #{pr.number} (0 Frontier calls)."
        if merged
        else (
            f"Autonomous Local Auto-Merge approved PR #{pr.number}, but merge failed: {merge_error}"
            if merge_error
            else f"Autonomous Local Auto-Merge approved PR #{pr.number} (0 Frontier calls; auto_merge disabled)."
        )
    )
    audit.record_role_event(
        run_id=run_id,
        role=RoleName.MERGE,
        model="deterministic-local-auto-merge",
        iteration=iteration,
        decision="approve" if not merge_error else "approve_merge_failed",
        usage=TokenUsage(),
        transcript=[{"role": "system", "content": summary_text}],
        structured_output={
            "local_auto_merge": True,
            "decision": "approve",
            "summary": summary_text,
            "merged": merged,
            "merge_method": settings.merge_method,
            "ci_status": ci_status.model_dump() if ci_status is not None else None,
            "router_decision": pre_merge_decision.model_dump(),
            "integrity_report": integrity_report.model_dump(),
        },
    )

    comment_body = render_local_auto_merge_pr_comment(
        pre_merge_decision,
        merged=merged,
        auto_merge_enabled=settings.auto_merge,
        qa_command_evidence=qa_command_evidence,
        escalated_reason=f"Merge failed: {merge_error}" if merge_error else "",
    )
    github.add_pr_comment(pr.number, comment_body)

    if merge_error:
        github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
        return ExternalUATExecutionOutcome(
            final_status=StatusLabel.NEEDS_HUMAN,
            decision="approve_merge_failed",
            merged=False,
            local_auto_merged=False,
            reason=summary_text,
            settings=settings,
        )

    if merged:
        github.set_status_label(issue.number, StatusLabel.DONE)
        try:
            from vibefab.rescope.executor import maybe_complete_tracking_parent

            maybe_complete_tracking_parent(
                github,
                issue,
                config=config,
                target_config=target_config,
                worktree_path=handle.worktree_path,
                audit=audit,
                run_id=run_id,
                iteration=iteration,
                coordinator=coordinator,
                in_flight_issues_provider=in_flight_issues_provider,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Tracking parent completion check failed after merging #%d: %s",
                issue.number,
                exc,
            )
        return ExternalUATExecutionOutcome(
            final_status=StatusLabel.DONE,
            decision="approve",
            merged=True,
            local_auto_merged=True,
            reason=summary_text,
            settings=settings,
        )

    github.set_status_label(issue.number, StatusLabel.READY_FOR_MERGE)
    return ExternalUATExecutionOutcome(
        final_status=StatusLabel.READY_FOR_MERGE,
        decision="approve",
        merged=False,
        local_auto_merged=False,
        reason=summary_text,
        settings=settings,
    )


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
    pre_merge_decision: PreMergeRouteDecision | None = None,
    adversarial_security_paths_hit: list[str] | None = None,
    adversarial_security_reasons: list[str] | None = None,
    verified_head_sha: str = "",
    sandbox_services: list[str] | None = None,
    parent_story_context: str = "",
    extra_merge_rounds: int = 0,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    coordinator: RepoCoordinator | None = None,
    in_flight_issues_provider: Callable[[], Collection[int]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> ExternalUATExecutionOutcome:
    """Run external UAT against `pr` in `handle.worktree_path` and apply the merge/rework contract."""
    eff_model = cli_model
    eff_effort = cli_effort
    if (
        pre_merge_decision is not None
        and pre_merge_decision.route == "frontier_merge"
        and config.router.enabled
    ):
        if not (eff_model and eff_model.strip()) and pre_merge_decision.resolved_model:
            eff_model = pre_merge_decision.resolved_model
        if not (eff_effort and eff_effort.strip()) and pre_merge_decision.resolved_effort:
            eff_effort = pre_merge_decision.resolved_effort

    settings = resolve_uat_settings(
        factory_uat=config.external_uat,
        target_config=target_config,
        issue_metadata=metadata,
        worktree_path=handle.worktree_path,
        cli_provider=cli_provider,
        cli_model=eff_model,
        cli_effort=eff_effort,
        cli_skill=cli_skill,
        force_enabled=force_enabled,
    )
    if (
        pre_merge_decision is not None
        and pre_merge_decision.route == "frontier_merge"
        and config.router.enabled
    ):
        if not (cli_model and cli_model.strip()) and not (metadata.uat.model and metadata.uat.model.strip()):
            settings.sources["model"] = f"router:{pre_merge_decision.frontier_tier}"
        if not (cli_effort and cli_effort.strip()) and not (metadata.uat.effort and metadata.uat.effort.strip()):
            settings.sources["effort"] = f"router:{pre_merge_decision.frontier_tier}"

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
    consolidated_adv = bool(
        pre_merge_decision is not None and pre_merge_decision.consolidated_adversarial_security
    )
    skip_test_rerun = bool(
        config.router.enabled and config.router.skip_frontier_test_rerun_when_verified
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
        consolidated_adversarial_security=consolidated_adv,
        adversarial_security_paths_hit=adversarial_security_paths_hit,
        adversarial_security_reasons=adversarial_security_reasons,
        skip_test_rerun_when_verified=skip_test_rerun,
        verified_head_sha=verified_head_sha,
        sandbox_services=sandbox_services,
        parent_story_context=parent_story_context,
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
            "=== Merge Gate: provider=%s model=%s effort=%s skill=%s consolidated_adv=%s (issue #%d, PR #%d) ===",
            provider.name,
            provider.normalize_model(settings.model),
            provider.normalize_effort(settings.effort),
            settings.skill.name if settings.skill else "(default)",
            consolidated_adv,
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
                "consolidated_adversarial_security": consolidated_adv,
                "router_decision": (
                    pre_merge_decision.model_dump() if pre_merge_decision is not None else None
                ),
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
            "consolidated_adversarial_security": consolidated_adv,
            "router_decision": (
                pre_merge_decision.model_dump() if pre_merge_decision is not None else None
            ),
        },
    )

    if verdict.decision == "approve":
        merged = False
        merge_error = ""
        if settings.auto_merge:
            merge_res = _merge_pr_serialized(
                config=config,
                target_config=target_config,
                github=github,
                workspace=workspace,
                handle=handle,
                pr=pr,
                settings=settings,
                coordinator=coordinator,
                sleep_fn=sleep_fn,
                monotonic_fn=monotonic_fn,
            )
            if merge_res.drift_rework_reason:
                github.add_pr_comment(
                    pr.number,
                    f"{UAT_COMMENT_MARKER}\n{UAT_REJECTION_MARKER}\n"
                    f"### Merge Gate Deferred — **CHANGES REQUESTED (Main Drift)**\n"
                    f"{merge_res.drift_rework_reason}\n\n{merge_res.drift_rework_details}",
                )
                github.set_status_label(issue.number, StatusLabel.CHANGES_REQUESTED)
                return ExternalUATExecutionOutcome(
                    final_status=StatusLabel.CHANGES_REQUESTED,
                    decision="request_changes",
                    merged=False,
                    reason=merge_res.drift_rework_reason,
                    settings=settings,
                    result=result,
                )
            merged = merge_res.merged
            merge_error = merge_res.merge_error
            if merge_error:
                logger.error("Failed to merge approved PR #%d: %s", pr.number, merge_error)

        comment_body = render_uat_pr_comment(
            result,
            merged=merged,
            auto_merge_enabled=settings.auto_merge,
            escalated_reason=f"Merge failed: {merge_error}" if merge_error else "",
            pre_merge_decision=pre_merge_decision,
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
            try:
                from vibefab.rescope.executor import maybe_complete_tracking_parent

                maybe_complete_tracking_parent(
                    github,
                    issue,
                    config=config,
                    target_config=target_config,
                    worktree_path=handle.worktree_path,
                    audit=audit,
                    run_id=run_id,
                    iteration=iteration,
                    on_event=on_event,
                    coordinator=coordinator,
                    in_flight_issues_provider=in_flight_issues_provider,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Tracking parent completion check failed after merging #%d: %s",
                    issue.number,
                    exc,
                )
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
    prior_finding_counts = extract_prior_uat_finding_counts(issue, pr)
    prior_rejections = len(prior_finding_counts)
    next_round = prior_rejections + 1
    effective_max_rounds = (
        settings.max_uat_rounds + max(0, int(extra_merge_rounds))
        if settings.max_uat_rounds > 0
        else 0
    )
    bonus_cap = max(0, int(settings.convergence_bonus_rounds))
    hard_max_rounds = effective_max_rounds + bonus_cap if effective_max_rounds > 0 else 0
    prev_findings = next((c for c in reversed(prior_finding_counts) if c is not None), None)
    current_findings = len(verdict.findings)
    is_converging = (
        current_findings > 0
        and prev_findings is not None
        and current_findings < prev_findings
    )
    convergence_note = ""
    if (
        effective_max_rounds > 0
        and next_round > effective_max_rounds
        and is_converging
        and next_round <= hard_max_rounds
    ):
        exceeded_rounds = False
        bonus_used = next_round - effective_max_rounds
        convergence_note = (
            f"Findings reduced ({prev_findings} -> {current_findings}); granted convergence "
            f"continuation (bonus round {bonus_used}/{bonus_cap})."
        )
        logger.info(
            "PR #%d Merge gate converging (%d -> %d findings); granting bonus round %d/%d",
            pr.number,
            prev_findings,
            current_findings,
            bonus_used,
            bonus_cap,
        )
    else:
        exceeded_rounds = effective_max_rounds > 0 and next_round > effective_max_rounds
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
        pre_merge_decision=pre_merge_decision,
        convergence_note=convergence_note,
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
    round_cap_display = hard_max_rounds if convergence_note else settings.max_uat_rounds
    return ExternalUATExecutionOutcome(
        final_status=StatusLabel.CHANGES_REQUESTED,
        decision="request_changes",
        merged=False,
        reason=(
            f"Merge gate requested changes (round {next_round}/{round_cap_display}"
            + (f"; {convergence_note}" if convergence_note else "")
            + f"): {verdict.summary}"
        ),
        settings=settings,
        result=result,
    )
