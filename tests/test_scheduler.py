"""Tests for deterministic priority and dependency DAG scheduling."""

from __future__ import annotations

from vibefab.models import GitHubIssue, PullRequestInfo, StatusLabel
from vibefab.scheduler import build_queue_snapshot, select_next_work_item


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


def test_backlog_issue_skipped_by_scheduler_even_with_ready_label() -> None:
    issues = [
        GitHubIssue(
            number=20,
            title="Backlog only",
            labels=["story", StatusLabel.BACKLOG.value, "priority:P0"],
        ),
        GitHubIssue(
            number=21,
            title="Backlog plus stray ready",
            labels=["story", StatusLabel.BACKLOG.value, StatusLabel.READY.value, "priority:P0"],
        ),
    ]
    snap = build_queue_snapshot(issues)
    assert snap.ready_eligible == []
    assert select_next_work_item(issues) is None


def test_direct_run_blocks_backlog_and_unlabeled_without_override() -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    import pytest

    from vibefab.orchestrator import FactoryOrchestrator
    from vibefab.scheduler import validate_direct_run_eligibility

    backlog_issue = GitHubIssue(
        number=42, title="Backlog story", labels=["story", StatusLabel.BACKLOG.value]
    )
    unlabeled_issue = GitHubIssue(number=43, title="Unlabeled story", labels=["story"])
    ready_issue = GitHubIssue(
        number=44, title="Ready story", labels=["story", StatusLabel.READY.value]
    )
    rework_issue = GitHubIssue(
        number=45, title="Rework story", labels=["story", StatusLabel.CHANGES_REQUESTED.value]
    )
    closed_issue = GitHubIssue(
        number=46, title="Closed story", state="closed", labels=[StatusLabel.READY.value]
    )
    pr_item = GitHubIssue(
        number=47, title="PR", is_pull_request=True, labels=[StatusLabel.READY.value]
    )

    orch = object.__new__(FactoryOrchestrator)
    orch.github = Mock()
    orch.github.list_issues.return_value = [backlog_issue]
    orch.github.list_open_prs.return_value = []
    orch.github.find_open_pr_for_issue.return_value = None
    orch.config = SimpleNamespace(
        external_uat=SimpleNamespace(enabled=False),
        rescope=SimpleNamespace(enabled=False),
    )
    orch._execute_work_item = Mock()  # type: ignore[method-assign]

    # Run next skips backlog; Run issue must block it before PR lookup or execution.
    assert orch.run_next() is None
    orch.github.get_issue.return_value = backlog_issue
    with pytest.raises(ValueError, match="status:backlog"):
        orch.run_issue(42)
    orch._execute_work_item.assert_not_called()
    orch.github.find_open_pr_for_issue.assert_not_called()

    # Unlabeled (untracked) open issue is also blocked by default.
    orch.github.get_issue.return_value = unlabeled_issue
    with pytest.raises(ValueError, match="no factory status label"):
        orch.run_issue(43)
    orch._execute_work_item.assert_not_called()

    # Explicit override dispatches backlog and unlabeled issues.
    orch.github.get_issue.return_value = backlog_issue
    orch.run_issue(42, allow_unready=True)
    orch._execute_work_item.assert_called_once()

    orch._execute_work_item.reset_mock()
    orch.github.get_issue.return_value = unlabeled_issue
    orch.run_issue(43, allow_unready=True)
    orch._execute_work_item.assert_called_once()

    # Ready and rework flows remain allowed without override.
    orch._execute_work_item.reset_mock()
    orch.github.get_issue.return_value = ready_issue
    orch.run_issue(44)
    orch._execute_work_item.assert_called_once()

    orch._execute_work_item.reset_mock()
    orch.github.get_issue.return_value = rework_issue
    orch.run_issue(45)
    orch._execute_work_item.assert_called_once()
    assert orch._execute_work_item.call_args.args[0].is_rework is True

    # Closed issues and PRs are blocked even with allow_unready=True.
    with pytest.raises(ValueError, match="closed"):
        validate_direct_run_eligibility(closed_issue, allow_unready=True)
    with pytest.raises(ValueError, match="pull request"):
        validate_direct_run_eligibility(pr_item, allow_unready=True)


def test_set_status_label_strips_status_backlog() -> None:
    from vibefab.github_client import InMemoryGitHubControlPlane

    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        number=50,
        title="Backlog story",
        body="Draft body",
        labels=["story", "priority:P1", StatusLabel.BACKLOG.value],
    )

    github.set_status_label(50, StatusLabel.READY)
    updated = github.get_issue(50)
    assert StatusLabel.READY.value in updated.labels
    assert StatusLabel.BACKLOG.value not in updated.labels
    assert "story" in updated.labels
    assert "priority:P1" in updated.labels

    # Also verify direct transition from backlog -> in-progress strips status:backlog
    github.set_status_label(50, StatusLabel.BACKLOG)
    github.set_status_label(50, StatusLabel.IN_PROGRESS)
    in_prog = github.get_issue(50)
    assert StatusLabel.IN_PROGRESS.value in in_prog.labels
    assert StatusLabel.BACKLOG.value not in in_prog.labels


def test_story_affinity_prioritizes_active_and_partial_parent_stories_and_spills_over() -> None:
    from vibefab.scheduler import select_next_work_items

    issues = [
        # Parent story #100 has sibling #101 currently in-progress and #102 ready
        GitHubIssue(
            number=100,
            title="Parent Story A",
            labels=[StatusLabel.TRACKING.value, "priority:P1"],
        ),
        GitHubIssue(
            number=101,
            title="Story A - Task 1",
            labels=[StatusLabel.IN_PROGRESS.value, "priority:P1"],
            body="<!-- factory-meta\nsplit_from: 100\n-->",
        ),
        GitHubIssue(
            number=102,
            title="Story A - Task 2",
            labels=[StatusLabel.READY.value, "priority:P1"],
            body="<!-- factory-meta\nsplit_from: 100\n-->",
        ),
        # Parent story #200 has one task done (#201) and one ready (#202) -> partial story
        GitHubIssue(
            number=200,
            title="Parent Story B",
            labels=[StatusLabel.TRACKING.value, "priority:P1"],
        ),
        GitHubIssue(
            number=201,
            title="Story B - Task 1",
            state="closed",
            labels=[StatusLabel.DONE.value, "priority:P1"],
            body="<!-- factory-meta\nsplit_from: 200\n-->",
        ),
        GitHubIssue(
            number=202,
            title="Story B - Task 2",
            labels=[StatusLabel.READY.value, "priority:P1"],
            body="<!-- factory-meta\nsplit_from: 200\n-->",
        ),
        # Standalone unrelated same-priority story with lower issue number
        GitHubIssue(
            number=50,
            title="Unrelated Story C",
            labels=[StatusLabel.READY.value, "priority:P1"],
        ),
    ]

    snap = build_queue_snapshot(issues, in_flight_issues={101})
    assert 100 in snap.active_parent_stories
    assert 200 in snap.partial_parent_stories

    # Story-affinity order: active parent sibling (#102) -> partial parent sibling (#202) -> unrelated (#50)
    assert [w.issue.number for w in snap.ready_eligible] == [102, 202, 50]

    # Batch selection fills multiple parallel slots, spilling over across unblocked stories
    picked = select_next_work_items(
        issues,
        max_items=3,
        in_flight_issues={101},
        story_affinity=True,
    )
    assert [c.issue_number for c in picked] == [102, 202, 50]
    assert picked[0].story_affinity_tier == 0
    assert picked[1].story_affinity_tier == 1
    assert picked[2].story_affinity_tier == 3

    # Excluding #102 as in-flight immediately spills over to #202 then #50
    picked_spill = select_next_work_items(
        issues,
        max_items=2,
        in_flight_issues={101, 102},
        story_affinity=True,
    )
    assert [c.issue_number for c in picked_spill] == [202, 50]


def test_select_next_work_items_non_gpu_only_filters_out_local_llm_work() -> None:
    from vibefab.scheduler import select_next_work_items

    issues = [
        GitHubIssue(
            number=10,
            title="Ready local build story",
            labels=[StatusLabel.READY.value, "priority:P0"],
        ),
        GitHubIssue(
            number=11,
            title="Ready for Frontier UAT merge",
            labels=[StatusLabel.READY_FOR_UAT.value, "priority:P1"],
        ),
        GitHubIssue(
            number=12,
            title="Needs Frontier rescope",
            labels=[StatusLabel.NEEDS_RESCOPE.value, "priority:P1"],
        ),
    ]
    open_prs = [
        PullRequestInfo(
            number=88,
            title="[Factory #11] UAT PR",
            head_branch="factory/issue-11",
            body="Closes #11",
        )
    ]

    # When GPU is busy (allow_local_llm=False), only non-GPU Frontier items are selected
    picked = select_next_work_items(
        issues,
        open_prs=open_prs,
        max_items=4,
        allow_local_llm=False,
        allow_non_gpu=True,
        include_merge=True,
        include_rescope=True,
    )
    assert [c.kind for c in picked] == ["merge", "rescope"]
    assert [c.issue_number for c in picked] == [11, 12]
    assert all(not c.requires_local_llm for c in picked)


