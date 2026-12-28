"""Deterministic priority and dependency DAG scheduler for GitHub issues."""

from __future__ import annotations

from pydantic import BaseModel, Field

from software_factory.github_client import _pr_matches_issue
from software_factory.issue_parser import parse_issue_metadata
from software_factory.models import (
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
        if issue.has_label(StatusLabel.NEEDS_HUMAN.value):
            snapshot.needs_human.append(issue.number)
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
    snapshot.needs_human.sort()
    return snapshot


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
