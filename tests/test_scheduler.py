"""Tests for deterministic priority and dependency DAG scheduling."""

from __future__ import annotations

from software_factory.models import GitHubIssue, PullRequestInfo, StatusLabel
from software_factory.scheduler import build_queue_snapshot, select_next_work_item


def test_scheduler_respects_priority_and_dependencies() -> None:
    issues = [
        GitHubIssue(number=1, title="Foundation", state="closed", labels=["priority:P0"]),
        GitHubIssue(number=2, title="Open prereq", state="open", labels=["status:in-progress"]),
        GitHubIssue(
            number=3,
            title="Blocked by #2",
            labels=[StatusLabel.READY.value, "priority:P0"],
            body="<!-- factory-meta\ndepends_on: [#2]\n-->",
        ),
        GitHubIssue(
            number=4,
            title="Normal ready",
            labels=[StatusLabel.READY.value, "priority:P2"],
            body="<!-- factory-meta\ndepends_on: [#1]\n-->",
        ),
        GitHubIssue(
            number=5,
            title="High priority ready",
            labels=[StatusLabel.READY.value, "priority:P1"],
            body="<!-- factory-meta\ndepends_on: [#1]\n-->",
        ),
    ]

    snap = build_queue_snapshot(issues)
    assert [w.issue.number for w in snap.ready_eligible] == [5, 4]
    assert snap.waiting_on_dependencies == [(3, [2])]
    assert snap.in_progress == [2]

    chosen = select_next_work_item(issues)
    assert chosen is not None
    assert chosen.issue.number == 5
    assert chosen.is_rework is False


def test_changes_requested_always_preempts_new_ready_issues() -> None:
    issues = [
        GitHubIssue(
            number=10,
            title="Critical new feature",
            labels=[StatusLabel.READY.value, "priority:P0"],
        ),
        GitHubIssue(
            number=7,
            title="Low priority PR with review feedback",
            labels=[StatusLabel.CHANGES_REQUESTED.value, "priority:P3"],
        ),
    ]
    open_prs = [
        PullRequestInfo(
            number=101,
            title="[Factory #7] Low priority PR",
            head_branch="factory/issue-7-low-priority-pr",
            body="Closes #7",
        )
    ]

    chosen = select_next_work_item(issues, open_prs=open_prs)
    assert chosen is not None
    assert chosen.issue.number == 7
    assert chosen.is_rework is True
    assert chosen.existing_pr is not None
    assert chosen.existing_pr.number == 101
