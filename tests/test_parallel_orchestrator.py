"""Tests for parallel coordination: serialized merge, parent acceptance race, cancellation, and concurrent daemon."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from vibefab.audit import AuditStore
from vibefab.config import (
    FactoryConfig,
    ParallelExecutionConfig,
    TargetRepoCommands,
    TargetRepoConfig,
)
from vibefab.coordination import RepoCoordinator, RunCancelledError
from vibefab.frontier import FrontierTurnResult
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.models import (
    CommandEvidence,
    GitHubIssue,
    MergeConflictFile,
    MergeConflictInfo,
    RoleName,
    RunSummary,
    StatusLabel,
    TokenUsage,
)
from vibefab.rescope.executor import maybe_complete_tracking_parent
from vibefab.uat.executor import ResolvedUATSettings, _merge_pr_serialized
from vibefab.workspace.base import WorkspaceHandle


def _make_target_config() -> TargetRepoConfig:
    return TargetRepoConfig(commands=TargetRepoCommands(test="pytest -q"))


def test_serialized_merge_syncs_main_drift_reverifies_and_merges(tmp_path: Path) -> None:
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        number=10, title="Feature A", body="Body", labels=[StatusLabel.READY_FOR_UAT.value]
    )
    pr = github.open_or_update_pr(
        head_branch="factory/issue-10",
        base_branch="main",
        title="[Factory #10] Feature A",
        body="Closes #10",
    )

    workspace = Mock()
    workspace.sync_branch_with_base.return_value = (True, True, None)  # drifted=True, clean=True, no conflict
    workspace.run_command.return_value = CommandEvidence(
        name="test", command="pytest -q", exit_code=0, stdout="ok", stderr="", duration_seconds=0.2
    )
    workspace.push_branch.return_value = None

    handle = WorkspaceHandle(
        issue_number=10,
        branch_name="factory/issue-10",
        base_branch="main",
        worktree_path=tmp_path,
    )
    cfg = FactoryConfig(
        target_repo="acme/demo",
        parallel=ParallelExecutionConfig(serialize_merges=True, reverify_on_main_drift=True),
    )
    settings = ResolvedUATSettings(merge_method="squash", delete_branch=True)

    res = _merge_pr_serialized(
        config=cfg,
        target_config=_make_target_config(),
        github=github,
        workspace=workspace,
        handle=handle,
        pr=pr,
        settings=settings,
        coordinator=RepoCoordinator(),
    )

    assert res.merged is True
    assert res.drift_rework_reason == ""
    assert res.synced_with_main is True
    workspace.sync_branch_with_base.assert_called_once_with(handle)
    workspace.run_command.assert_called_once()
    workspace.push_branch.assert_called_once_with(handle)
    assert github.find_open_pr_for_issue(10) is None


def test_serialized_merge_routes_conflict_and_post_sync_qa_failure_to_changes_requested(
    tmp_path: Path,
) -> None:
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        number=11, title="Feature B", body="Body", labels=[StatusLabel.READY_FOR_UAT.value]
    )
    pr = github.open_or_update_pr(
        head_branch="factory/issue-11",
        base_branch="main",
        title="[Factory #11] Feature B",
        body="Closes #11",
    )

    handle = WorkspaceHandle(
        issue_number=11,
        branch_name="factory/issue-11",
        base_branch="main",
        worktree_path=tmp_path,
    )
    cfg = FactoryConfig(target_repo="acme/demo")
    settings = ResolvedUATSettings(merge_method="squash", delete_branch=True)

    # Case 1: Merge conflict on main drift (drifted=True, clean=False) -> drift_rework_reason set
    ws_conflict = Mock()
    ws_conflict.sync_branch_with_base.return_value = (
        True,
        False,
        MergeConflictInfo(
            base_branch="main",
            conflicting_files=[MergeConflictFile(path="src/app.py")],
            raw_output="CONFLICT (content): Merge conflict in src/app.py",
        ),
    )
    res_conflict = _merge_pr_serialized(
        config=cfg,
        target_config=_make_target_config(),
        github=github,
        workspace=ws_conflict,
        handle=handle,
        pr=pr,
        settings=settings,
        coordinator=RepoCoordinator(),
    )
    assert res_conflict.merged is False
    assert res_conflict.drift_rework_reason != ""
    assert "src/app.py" in res_conflict.drift_rework_reason

    # Case 2: Clean sync on main drift, but post-sync QA step fails -> drift_rework_reason set
    ws_qa_fail = Mock()
    ws_qa_fail.sync_branch_with_base.return_value = (True, True, None)
    ws_qa_fail.run_command.return_value = CommandEvidence(
        name="test",
        command="pytest -q",
        exit_code=1,
        stdout="1 failed",
        stderr="AssertionError",
        duration_seconds=0.4,
    )
    res_qa = _merge_pr_serialized(
        config=cfg,
        target_config=_make_target_config(),
        github=github,
        workspace=ws_qa_fail,
        handle=handle,
        pr=pr,
        settings=settings,
        coordinator=RepoCoordinator(),
    )
    assert res_qa.merged is False
    assert res_qa.drift_rework_reason != ""
    assert "pytest" in res_qa.drift_rework_details


def test_parent_acceptance_single_flight_lock_and_in_flight_sibling_deferral(
    tmp_path: Path,
) -> None:
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    parent = github.create_issue(
        number=100,
        title="Tracking Parent Story",
        body="Parent story acceptance criteria",
        labels=["story", StatusLabel.TRACKING.value],
    )
    sub1 = github.create_issue(
        number=101,
        title="Sub-task 1",
        body="<!-- factory-meta\nsplit_from: 100\n-->",
        labels=["story", StatusLabel.DONE.value],
    )
    sub2 = github.create_issue(
        number=102,
        title="Sub-task 2",
        body="<!-- factory-meta\nsplit_from: 100\n-->",
        labels=["story", StatusLabel.DONE.value],
    )
    github.close_issue(101)
    github.close_issue(102)

    coord = RepoCoordinator()

    # 1. If a sibling (#102) is still reported in-flight, parent completion MUST defer!
    deferred = maybe_complete_tracking_parent(
        github,
        sub1,
        coordinator=coord,
        in_flight_issues_provider=lambda: {102},
    )
    assert deferred == []
    assert github.get_issue(parent.number).state == "open"

    # 2. Two concurrent sibling completions racing to close the parent trigger parent review strictly ONCE
    review_calls: list[int] = []
    barrier = threading.Barrier(2)

    class _FakeParentProvider:
        name = "fake-frontier"

        def normalize_model(self, model: str | None) -> str:
            return model or "fake/frontier"

        def normalize_effort(self, effort: str | None) -> str:
            return effort or "medium"

        def run_turn(self, request: Any, **kwargs: Any) -> FrontierTurnResult:
            review_calls.append(1)
            time.sleep(0.05)
            payload = {
                "decision": "approve",
                "summary": "All parent acceptance criteria satisfied",
                "missing_criteria": [],
                "follow_up_stories": [],
            }
            return FrontierTurnResult(
                provider="fake-frontier",
                model="fake/frontier",
                effort="medium",
                raw_text=json.dumps(payload),
                payload=payload,
                success=True,
                prompt_tokens=100,
                completion_tokens=40,
                estimated_cost_usd=0.01,
            )

    cfg = FactoryConfig(target_repo="acme/demo")
    results: list[list[int]] = []

    def _worker(issue: GitHubIssue) -> None:
        barrier.wait(timeout=2.0)
        closed = maybe_complete_tracking_parent(
            github,
            issue,
            config=cfg,
            worktree_path=tmp_path,
            frontier_provider_override=_FakeParentProvider(),
            coordinator=coord,
            in_flight_issues_provider=lambda: set(),
        )
        results.append(closed)

    t1 = threading.Thread(target=_worker, args=(sub1,))
    t2 = threading.Thread(target=_worker, args=(sub2,))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    # Exactly ONE thread ran the parent acceptance review and closed #100
    assert len(review_calls) == 1
    assert sorted(results) == [[], [100]]
    assert github.get_issue(100).state == "closed"


def test_audit_store_wal_handles_concurrent_multi_run_writes(tmp_path: Path) -> None:
    store = AuditStore(db_path=tmp_path / "audit.db", artifacts_dir=tmp_path / "artifacts")
    errors: list[Exception] = []

    def _writer(idx: int) -> None:
        try:
            run_id = f"run-{idx}"
            store.start_run(
                run_id=run_id,
                issue_number=idx,
                issue_title=f"Issue {idx}",
                is_rework=False,
                branch_name=f"factory/issue-{idx}",
                target_repo="acme/demo",
            )
            for step in range(1, 11):
                store.record_role_event(
                    run_id=run_id,
                    role=RoleName.DEVELOPER,
                    model="local/qwen4",
                    iteration=step,
                    decision="done",
                    usage=TokenUsage(prompt_tokens=100, completion_tokens=20),
                    transcript=[{"role": "assistant", "content": f"step-{step}"}],
                    structured_output={"summary": f"step {step}"},
                )
            store.finish_run(
                RunSummary(
                    run_id=run_id,
                    target_repo="acme/demo",
                    issue_number=idx,
                    issue_title=f"Issue {idx}",
                    is_rework=False,
                    final_status=StatusLabel.DONE.value,
                    branch_name=f"factory/issue-{idx}",
                )
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(1, 5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert errors == []
    summaries = store.list_runs(limit=20, target_repo="acme/demo")
    assert len(summaries) == 4


def test_orchestrator_parallel_daemon_runs_issues_concurrently_and_supports_cancel() -> None:
    from vibefab.hw_scheduler import HardwareAdmissionController
    from vibefab.orchestrator import FactoryOrchestrator

    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        number=1, title="Issue 1", body="Body 1", labels=[StatusLabel.READY.value, "priority:P1"]
    )
    github.create_issue(
        number=2, title="Issue 2", body="Body 2", labels=[StatusLabel.READY.value, "priority:P1"]
    )

    cfg = FactoryConfig(
        target_repo="acme/demo",
        parallel=ParallelExecutionConfig(
            enabled=True,
            max_parallel_issues=2,
            max_local_llm_workers=2,
            spawn_cooldown_seconds=0.0,
        ),
    )

    orch = object.__new__(FactoryOrchestrator)
    orch.config = cfg
    orch.github = github
    orch.keep_worktree = True
    orch.on_event = None
    orch.coordinator = RepoCoordinator()
    orch.hw_controller = HardwareAdmissionController(cfg.parallel)
    orch.hw_controller.record_sample(gpu_util_pct=20.0, gpu_vram_pct=30.0, cpu_pct=20.0, ram_pct=30.0)
    orch._pool_lock = threading.RLock()
    orch._active_workers = {}
    orch._in_flight_issues = set()
    orch._cancel_events = {}
    orch.profile_name = "local"
    orch.maybe_auto_trigger_system_audit = Mock()  # type: ignore[method-assign]

    both_started = threading.Barrier(2)
    completed: list[int] = []
    stop_event = threading.Event()

    def _fake_execute(item: Any, **kwargs: Any) -> RunSummary:
        # Both issues MUST enter execution simultaneously (proving true concurrency)
        both_started.wait(timeout=3.0)
        github.set_status_label(item.issue.number, StatusLabel.DONE)
        github.close_issue(item.issue.number)
        completed.append(item.issue.number)
        if len(completed) >= 2:
            stop_event.set()
        return RunSummary(
            run_id=kwargs.get("run_id") or f"run-{item.issue.number}",
            target_repo="acme/demo",
            issue_number=item.issue.number,
            issue_title=item.issue.title,
            is_rework=False,
            final_status=StatusLabel.DONE.value,
            branch_name=f"factory/issue-{item.issue.number}",
        )

    orch._execute_work_item = _fake_execute  # type: ignore[method-assign]

    orch.run_daemon(max_polls=5, stop_event=stop_event, sleep_fn=lambda _: time.sleep(0.01))
    assert sorted(completed) == [1, 2]

    # Verify cooperative cancel_run sets the registered cancel_event
    ev = threading.Event()
    orch._cancel_events["run-cancel-test"] = ev
    assert orch.cancel_run("run-cancel-test") is True
    assert ev.is_set() is True
    assert orch.cancel_run("non-existent") is False


def test_run_cancelled_error_is_distinct_exception() -> None:
    err = RunCancelledError("cancelled by user")
    assert isinstance(err, RuntimeError)
    assert "cancelled" in str(err)
