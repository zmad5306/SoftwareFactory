"""Deterministic priority and dependency DAG scheduler for GitHub issues."""

from __future__ import annotations

from pydantic import BaseModel, Field

from vibefab.github_client import _pr_matches_issue
from vibefab.issue_parser import parse_issue_metadata
from vibefab.models import (
    GitHubIssue,
    PullRequestInfo,
    ScheduledWorkItem,
    StatusLabel,
)


class QueueSnapshot(BaseModel):
    """Structured snapshot of the GitHub issue queue for CLI status reporting."""

    changes_requested: list[ScheduledWorkItem] = Field(default_factory=list)
    ready_eligible: list[ScheduledWorkItem] = Field(default_factory=list)
    waiting_on_dependencies: list[tuple[int, list[int]]] = Field(default_factory=list)
    in_progress: list[int] = Field(default_factory=list)
    ready_for_merge: list[int] = Field(default_factory=list)
    blocked: list[int] = Field(default_factory=list)
    needs_rescope: list[int] = Field(default_factory=list)
    tracking: list[int] = Field(default_factory=list)
    needs_human: list[int] = Field(default_factory=list)

    @property
    def ready_for_uat(self) -> list[int]:
        """Legacy alias for ready_for_merge."""
        return self.ready_for_merge


def _find_matching_pr(issue_number: int, open_prs: list[PullRequestInfo]) -> PullRequestInfo | None:
    for pr in open_prs:
        if _pr_matches_issue(pr, issue_number):
            return pr
    return None


def _unmet_dependencies(
    depends_on: list[int],
    issues_by_number: dict[int, GitHubIssue],
) -> list[int]:
    unmet: list[int] = []
    for dep_num in depends_on:
        dep_issue = issues_by_number.get(dep_num)
        if dep_issue is None or dep_issue.state != "closed":
            unmet.append(dep_num)
    return unmet


def build_queue_snapshot(
    issues: list[GitHubIssue],
    open_prs: list[PullRequestInfo] | None = None,
) -> QueueSnapshot:
    """Categorize open issues into scheduling buckets and sort eligible work deterministically."""
    prs = open_prs or []
    issues_by_number = {issue.number: issue for issue in issues}
    snapshot = QueueSnapshot()

    for issue in issues:
        if issue.state != "open" or issue.is_pull_request:
            continue

        if issue.has_label(StatusLabel.IN_PROGRESS.value):
            snapshot.in_progress.append(issue.number)
            continue
        if any(StatusLabel.is_ready_for_merge(lbl) for lbl in issue.labels):
            snapshot.ready_for_merge.append(issue.number)
            continue
        if issue.has_label(StatusLabel.BLOCKED.value):
            snapshot.blocked.append(issue.number)
            continue
        if issue.has_label(StatusLabel.NEEDS_RESCOPE.value):
            snapshot.needs_rescope.append(issue.number)
            continue
        if issue.has_label(StatusLabel.TRACKING.value):
            snapshot.tracking.append(issue.number)
            continue
        if issue.has_label(StatusLabel.NEEDS_HUMAN.value):
            snapshot.needs_human.append(issue.number)
            continue
        if issue.has_label(StatusLabel.BACKLOG.value):
            continue

        meta = parse_issue_metadata(issue)

        if issue.has_label(StatusLabel.CHANGES_REQUESTED.value):
            snapshot.changes_requested.append(
                ScheduledWorkItem(
                    issue=issue,
                    metadata=meta,
                    is_rework=True,
                    existing_pr=_find_matching_pr(issue.number, prs),
                )
            )
            continue

        if issue.has_label(StatusLabel.READY.value):
            unmet = _unmet_dependencies(meta.depends_on, issues_by_number)
            if unmet:
                snapshot.waiting_on_dependencies.append((issue.number, unmet))
            else:
                snapshot.ready_eligible.append(
                    ScheduledWorkItem(
                        issue=issue,
                        metadata=meta,
                        is_rework=False,
                        existing_pr=_find_matching_pr(issue.number, prs),
                    )
                )

    snapshot.changes_requested.sort(key=lambda w: (w.metadata.priority.value, w.issue.number))
    snapshot.ready_eligible.sort(key=lambda w: (w.metadata.priority.value, w.issue.number))
    snapshot.waiting_on_dependencies.sort(key=lambda pair: pair[0])
    snapshot.in_progress.sort()
    snapshot.ready_for_merge.sort()
    snapshot.blocked.sort()
    snapshot.needs_rescope.sort()
    snapshot.tracking.sort()
    snapshot.needs_human.sort()
    return snapshot


def validate_direct_run_eligibility(
    issue: GitHubIssue,
    *,
    allow_unready: bool = False,
) -> None:
    """Validate whether an issue may be dispatched directly via ``run_issue``.

    Blocks pull requests, closed issues, ``status:backlog`` stories, and unlabeled
    (untracked) open issues by default. Backlog and unlabeled issues require
    ``allow_unready=True`` to override. Preserves valid ready (including waiting
    on dependencies), rework (``status:changes-requested``), and retry flows.
    """
    if issue.is_pull_request:
        raise ValueError(f"#{issue.number} is a pull request, not an issue.")
    if issue.state != "open":
        raise ValueError(f"Issue #{issue.number} is {issue.state} and cannot be run.")
    if allow_unready:
        return

    if issue.has_label(StatusLabel.BACKLOG.value):
        raise ValueError(
            f"Issue #{issue.number} is labeled '{StatusLabel.BACKLOG.value}' and is not ready "
            "for implementation. Replace 'status:backlog' with 'status:ready' (or click "
            "Mark ready in the UI) before running, or pass --allow-unready to override."
        )
    if issue.has_label(StatusLabel.TRACKING.value):
        raise ValueError(
            f"Issue #{issue.number} is labeled '{StatusLabel.TRACKING.value}' and tracks "
            "linked sub-issues. Run its sub-issues instead (this parent will auto-close once "
            "all sub-issues complete), or pass --allow-unready to override."
        )

    managed_values = StatusLabel.all_managed_values()
    if not any(lbl.lower() in managed_values for lbl in issue.labels):
        raise ValueError(
            f"Issue #{issue.number} has no factory status label and is not ready for "
            "implementation. Add 'status:ready' (or click Mark ready in the UI) before "
            "running, or pass --allow-unready to override."
        )


def select_next_work_item(
    issues: list[GitHubIssue],
    open_prs: list[PullRequestInfo] | None = None,
) -> ScheduledWorkItem | None:
    """Pick the highest-priority eligible issue; changes-requested always preempts ready."""
    snapshot = build_queue_snapshot(issues, open_prs=open_prs)
    if snapshot.changes_requested:
        return snapshot.changes_requested[0]
    if snapshot.ready_eligible:
        return snapshot.ready_eligible[0]
    return None
