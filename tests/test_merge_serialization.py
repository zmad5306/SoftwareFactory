"""Tests for PR mergeability polling, transient 405 retry, and secondary main-drift re-sync."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from vibefab.audit import AuditStore
from vibefab.config import (
    ExternalUATConfig,
    FactoryConfig,
    ParallelExecutionConfig,
    TargetRepoCommands,
    TargetRepoConfig,
)
from vibefab.coordination import RepoCoordinator
from vibefab.github_client import InMemoryGitHubControlPlane, RestGitHubClient
from vibefab.models import (
    CommandEvidence,
    MergeConflictFile,
    MergeConflictInfo,
    ParsedIssueMetadata,
    PullRequestInfo,
    StatusLabel,
)
from vibefab.uat.custom_command import MockExternalUATProvider
from vibefab.uat.executor import (
    ResolvedUATSettings,
    _merge_pr_serialized,
    execute_external_uat,
)
from vibefab.uat.models import ExternalUATVerdict
from vibefab.workspace.base import WorkspaceHandle


def _make_405_http_error(message: str = "Pull Request is not mergeable") -> httpx.HTTPStatusError:
    req = httpx.Request("PUT", "https://api.github.com/repos/acme/demo/pulls/100/merge")
    resp = httpx.Response(405, json={"message": message}, request=req)
    return httpx.HTTPStatusError(
        "Client error '405 Method Not Allowed' for url "
        "'https://api.github.com/repos/acme/demo/pulls/100/merge'",
        request=req,
        response=resp,
    )


def _make_setup(
    tmp_path: Path,
    *,
    issue_number: int = 10,
) -> tuple[
    FactoryConfig,
    TargetRepoConfig,
    InMemoryGitHubControlPlane,
    PullRequestInfo,
    WorkspaceHandle,
    ResolvedUATSettings,
]:
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        number=issue_number,
        title=f"Story #{issue_number}",
        body="Body",
        labels=[StatusLabel.READY_FOR_MERGE.value],
    )
    branch = f"vibefab/issue-{issue_number}-story"
    pr = github.open_or_update_pr(
        head_branch=branch,
        base_branch="main",
        title=f"[VibeFab #{issue_number}] Story",
        body=f"Closes #{issue_number}",
    )
    handle = WorkspaceHandle(
        issue_number=issue_number,
        branch_name=branch,
        base_branch="main",
        worktree_path=tmp_path,
    )
    cfg = FactoryConfig(
        target_repo="acme/demo",
        state_dir=tmp_path / "state",
        parallel=ParallelExecutionConfig(serialize_merges=True, reverify_on_main_drift=True),
        external_uat=ExternalUATConfig(enabled=True, auto_merge=True),
    )
    target_cfg = TargetRepoConfig(commands=TargetRepoCommands(test="pytest -q"))
    settings = ResolvedUATSettings(auto_merge=True, merge_method="squash", delete_branch_on_merge=True)
    return cfg, target_cfg, github, pr, handle, settings


# ---------------------------------------------------------------------------
# 1. GitHub client & PullRequestInfo mergeability parsing
# ---------------------------------------------------------------------------


def test_rest_github_client_parses_pr_mergeability_and_polls_endpoint() -> None:
    calls: list[tuple[str, str]] = []
    poll_responses = [
        {"number": 42, "mergeable": None, "mergeable_state": "unknown"},
        {"number": 42, "mergeable": True, "mergeable_state": "CLEAN"},
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/repos/acme/demo/pulls":
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 42,
                        "title": "Fix race",
                        "body": "Closes #1",
                        "head": {"ref": "vibefab/issue-1-fix"},
                        "base": {"ref": "main"},
                        "html_url": "https://github.com/acme/demo/pull/42",
                        "mergeable": True,
                        "mergeable_state": "clean",
                    }
                ],
            )
        if request.method == "GET" and request.url.path == "/repos/acme/demo/pulls/42":
            payload = poll_responses.pop(0)
            return httpx.Response(200, json=payload)
        if request.method == "PATCH" and request.url.path == "/repos/acme/demo/pulls/42":
            return httpx.Response(
                200,
                json={
                    "number": 42,
                    "title": "Fix race updated",
                    "body": "Closes #1",
                    "html_url": "https://github.com/acme/demo/pull/42",
                    "mergeable": False,
                    "mergeable_state": "DIRTY",
                },
            )
        return httpx.Response(404, json={"message": "not found"})

    http_client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(_handler),
    )
    client = RestGitHubClient(repo="acme/demo", token="test-token", http_client=http_client)

    open_prs = client.list_open_prs()
    assert len(open_prs) == 1
    assert open_prs[0].mergeable is True
    assert open_prs[0].mergeable_state == "clean"

    updated_pr = client.open_or_update_pr(
        head_branch="vibefab/issue-1-fix",
        base_branch="main",
        title="Fix race updated",
        body="Closes #1",
    )
    assert updated_pr.mergeable is False
    assert updated_pr.mergeable_state == "dirty"

    assert client.get_pr_mergeability(42) == (None, "unknown")
    assert client.get_pr_mergeability(42) == (True, "clean")
    assert calls.count(("GET", "/repos/acme/demo/pulls/42")) == 2

    # Backward-compatible PullRequestInfo defaults when fields are omitted
    minimal = PullRequestInfo(number=7, title="Minimal", head_branch="feat/x")
    assert minimal.mergeable is None
    assert minimal.mergeable_state == ""


def test_in_memory_github_control_plane_mergeability_queue() -> None:
    gh = InMemoryGitHubControlPlane(repo="acme/demo")
    pr = gh.open_or_update_pr("vibefab/issue-1", "main", "Title", "Closes #1")
    assert gh.get_pr_mergeability(pr.number) == (True, "clean")

    gh.set_pr_mergeability(pr.number, [(None, "unknown"), (True, "CLEAN")])
    assert gh.get_pr_mergeability(pr.number) == (None, "unknown")
    assert gh.get_pr_mergeability(pr.number) == (True, "clean")
    # Sticks on final state once queue is drained
    assert gh.get_pr_mergeability(pr.number) == (True, "clean")


# ---------------------------------------------------------------------------
# 2. Post-push mergeability polling: None -> None -> True -> first merge_pr succeeds
# ---------------------------------------------------------------------------


def test_post_push_mergeability_polling_succeeds_on_first_merge_call(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg, target_cfg, github, pr, handle, settings = _make_setup(tmp_path)
    github.set_pr_mergeability(
        pr.number,
        [
            (None, "unknown"),
            (None, "unknown"),
            (True, "clean"),
        ],
    )

    merge_calls = 0
    real_merge = github.merge_pr

    def _counting_merge(*args: Any, **kwargs: Any) -> bool:
        nonlocal merge_calls
        merge_calls += 1
        return real_merge(*args, **kwargs)

    github.merge_pr = _counting_merge  # type: ignore[method-assign]

    workspace = Mock()
    workspace.sync_branch_with_base.return_value = (True, True, None)
    workspace.run_command.return_value = CommandEvidence(
        name="test", command="pytest -q", exit_code=0, stdout="ok", stderr="", duration_seconds=0.1
    )
    workspace.push_branch.return_value = None

    now = [0.0]
    sleeps: list[float] = []

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    with caplog.at_level(logging.INFO, logger="vibefab.uat.executor"):
        res = _merge_pr_serialized(
            config=cfg,
            target_config=target_cfg,
            github=github,
            workspace=workspace,
            handle=handle,
            pr=pr,
            settings=settings,
            coordinator=RepoCoordinator(),
            sleep_fn=_sleep,
            monotonic_fn=lambda: now[0],
        )

    assert res.merged is True
    assert res.drift_rework_reason == ""
    assert res.synced_with_main is True
    assert merge_calls == 1
    assert sleeps == [1.0, 2.0]
    workspace.push_branch.assert_called_once_with(handle)
    assert any("mergeability transition" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 3. Transient 405 followed by mergeable=True succeeds on retry (no changes-requested)
# ---------------------------------------------------------------------------


def test_transient_405_followed_by_mergeable_true_succeeds_without_rework(
    tmp_path: Path,
) -> None:
    cfg, target_cfg, github, pr, handle, settings = _make_setup(tmp_path)
    # First 405 inspection sees (None, "unknown"), then wait sees (True, "clean").
    github.set_pr_mergeability(
        pr.number,
        [
            (None, "unknown"),
            (True, "clean"),
        ],
    )

    real_merge = github.merge_pr
    attempts = 0

    def _flaky_merge(*args: Any, **kwargs: Any) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _make_405_http_error("Pull Request is not mergeable")
        return real_merge(*args, **kwargs)

    github.merge_pr = _flaky_merge  # type: ignore[method-assign]

    workspace = Mock()
    workspace.sync_branch_with_base.return_value = (False, True, None)
    workspace.get_changed_files.return_value = ["src/app.py"]
    workspace.get_diff.return_value = "diff --git a/src/app.py b/src/app.py\n+x = 1\n"

    now = [0.0]
    sleeps: list[float] = []

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    audit = AuditStore(db_path=tmp_path / "audit.db", artifacts_dir=tmp_path / "runs")
    issue = github.get_issue(10)
    run_id = "run-transient-405"
    audit.start_run(
        run_id=run_id,
        issue_number=issue.number,
        issue_title=issue.title,
        is_rework=False,
        branch_name=handle.branch_name,
    )
    provider = MockExternalUATProvider(
        handler=lambda _req: ExternalUATVerdict(decision="approve", summary="Looks great!")
    )

    outcome = execute_external_uat(
        config=cfg,
        target_config=target_cfg,
        github=github,
        workspace=workspace,
        handle=handle,
        audit=audit,
        issue=issue,
        metadata=ParsedIssueMetadata(),
        pr=pr,
        run_id=run_id,
        iteration=1,
        provider_override=provider,
        coordinator=RepoCoordinator(),
        sleep_fn=_sleep,
        monotonic_fn=lambda: now[0],
    )

    assert outcome.merged is True
    assert outcome.final_status == StatusLabel.DONE
    assert attempts == 2
    assert sleeps == [1.0]
    assert StatusLabel.DONE.value in github.get_issue(10).labels
    assert StatusLabel.CHANGES_REQUESTED.value not in github.get_issue(10).labels


def test_transient_405_when_mergeable_already_true_retries_and_merges(
    tmp_path: Path,
) -> None:
    cfg, target_cfg, github, pr, handle, settings = _make_setup(tmp_path)
    github.set_pr_mergeability(pr.number, (True, "clean"))

    real_merge = github.merge_pr
    attempts = 0

    def _flaky_merge(*args: Any, **kwargs: Any) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _make_405_http_error("Pull Request is not mergeable")
        return real_merge(*args, **kwargs)

    github.merge_pr = _flaky_merge  # type: ignore[method-assign]

    workspace = Mock()
    workspace.sync_branch_with_base.return_value = (False, True, None)

    now = [0.0]
    sleeps: list[float] = []

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    res = _merge_pr_serialized(
        config=cfg,
        target_config=target_cfg,
        github=github,
        workspace=workspace,
        handle=handle,
        pr=pr,
        settings=settings,
        coordinator=RepoCoordinator(),
        sleep_fn=_sleep,
        monotonic_fn=lambda: now[0],
    )

    assert res.merged is True
    assert res.drift_rework_reason == ""
    assert attempts == 2
    assert sleeps == [1.0]


# ---------------------------------------------------------------------------
# 4. Secondary main drift: behind -> clean re-sync + verify -> push -> merge
# ---------------------------------------------------------------------------


def test_secondary_main_drift_behind_resyncs_verifies_pushes_and_merges(
    tmp_path: Path,
) -> None:
    cfg, target_cfg, github, pr, handle, settings = _make_setup(tmp_path)
    # 1st poll after 405 -> behind; post-resync polls -> unknown -> clean.
    github.set_pr_mergeability(
        pr.number,
        [
            (True, "behind"),
            (None, "unknown"),
            (True, "clean"),
        ],
    )

    real_merge = github.merge_pr
    attempts = 0

    def _merge_with_secondary_drift(*args: Any, **kwargs: Any) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _make_405_http_error("Pull Request is not mergeable")
        return real_merge(*args, **kwargs)

    github.merge_pr = _merge_with_secondary_drift  # type: ignore[method-assign]

    workspace = Mock()
    # Initial sync saw no drift; secondary sync sees another PR landed on main and merges cleanly.
    workspace.sync_branch_with_base.side_effect = [
        (False, True, None),
        (True, True, None),
    ]
    workspace.run_command.return_value = CommandEvidence(
        name="test", command="pytest -q", exit_code=0, stdout="ok", stderr="", duration_seconds=0.1
    )
    workspace.push_branch.return_value = None

    now = [0.0]
    sleeps: list[float] = []

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    res = _merge_pr_serialized(
        config=cfg,
        target_config=target_cfg,
        github=github,
        workspace=workspace,
        handle=handle,
        pr=pr,
        settings=settings,
        coordinator=RepoCoordinator(),
        sleep_fn=_sleep,
        monotonic_fn=lambda: now[0],
    )

    assert res.merged is True
    assert res.drift_rework_reason == ""
    assert res.synced_with_main is True
    assert attempts == 2
    assert workspace.sync_branch_with_base.call_count == 2
    workspace.run_command.assert_called_once()
    workspace.push_branch.assert_called_once_with(handle)
    assert sleeps == [1.0]


def test_secondary_main_drift_conflict_fails_closed_to_changes_requested(
    tmp_path: Path,
) -> None:
    cfg, target_cfg, github, pr, handle, settings = _make_setup(tmp_path)
    github.set_pr_mergeability(pr.number, (True, "behind"))

    def _merge_405(*args: Any, **kwargs: Any) -> bool:
        raise _make_405_http_error("Pull Request is not mergeable")

    github.merge_pr = _merge_405  # type: ignore[method-assign]

    workspace = Mock()
    workspace.sync_branch_with_base.side_effect = [
        (False, True, None),
        (
            True,
            False,
            MergeConflictInfo(
                base_branch="main",
                conflicting_files=[MergeConflictFile(path="src/conflict.py")],
            ),
        ),
    ]

    res = _merge_pr_serialized(
        config=cfg,
        target_config=target_cfg,
        github=github,
        workspace=workspace,
        handle=handle,
        pr=pr,
        settings=settings,
        coordinator=RepoCoordinator(),
        sleep_fn=lambda _: None,
    )

    assert res.merged is False
    assert "src/conflict.py" in res.drift_rework_reason
    assert workspace.sync_branch_with_base.call_count == 2


# ---------------------------------------------------------------------------
# 5. Genuine dirty / mergeable=False conflict fails closed immediately
# ---------------------------------------------------------------------------


def test_genuine_dirty_conflict_fails_closed_to_changes_requested_immediately(
    tmp_path: Path,
) -> None:
    cfg, target_cfg, github, pr, handle, settings = _make_setup(tmp_path)
    github.set_pr_mergeability(pr.number, (False, "dirty"))

    attempts = 0

    def _merge_405(*args: Any, **kwargs: Any) -> bool:
        nonlocal attempts
        attempts += 1
        raise _make_405_http_error("Pull Request is not mergeable")

    github.merge_pr = _merge_405  # type: ignore[method-assign]

    workspace = Mock()
    workspace.sync_branch_with_base.return_value = (False, True, None)
    workspace.get_changed_files.return_value = ["src/app.py"]
    workspace.get_diff.return_value = "diff --git a/src/app.py b/src/app.py\n+x = 1\n"

    sleeps: list[float] = []
    audit = AuditStore(db_path=tmp_path / "audit.db", artifacts_dir=tmp_path / "runs")
    issue = github.get_issue(10)
    run_id = "run-dirty-conflict"
    audit.start_run(
        run_id=run_id,
        issue_number=issue.number,
        issue_title=issue.title,
        is_rework=False,
        branch_name=handle.branch_name,
    )
    provider = MockExternalUATProvider(
        handler=lambda _req: ExternalUATVerdict(decision="approve", summary="Approved")
    )

    outcome = execute_external_uat(
        config=cfg,
        target_config=target_cfg,
        github=github,
        workspace=workspace,
        handle=handle,
        audit=audit,
        issue=issue,
        metadata=ParsedIssueMetadata(),
        pr=pr,
        run_id=run_id,
        iteration=1,
        provider_override=provider,
        coordinator=RepoCoordinator(),
        sleep_fn=sleeps.append,
    )

    assert outcome.merged is False
    assert outcome.final_status == StatusLabel.CHANGES_REQUESTED
    assert attempts == 1
    assert sleeps == []
    assert StatusLabel.CHANGES_REQUESTED.value in github.get_issue(10).labels


def test_persistent_unknown_405_exhausts_bounded_retries_and_fails_closed(
    tmp_path: Path,
) -> None:
    cfg, target_cfg, github, pr, handle, settings = _make_setup(tmp_path)
    github.set_pr_mergeability(pr.number, (None, "unknown"))

    attempts = 0

    def _always_405(*args: Any, **kwargs: Any) -> bool:
        nonlocal attempts
        attempts += 1
        raise _make_405_http_error("Pull Request is not mergeable")

    github.merge_pr = _always_405  # type: ignore[method-assign]

    workspace = Mock()
    workspace.sync_branch_with_base.return_value = (False, True, None)

    now = [0.0]
    sleeps: list[float] = []

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    res = _merge_pr_serialized(
        config=cfg,
        target_config=target_cfg,
        github=github,
        workspace=workspace,
        handle=handle,
        pr=pr,
        settings=settings,
        coordinator=RepoCoordinator(),
        sleep_fn=_sleep,
        monotonic_fn=lambda: now[0],
    )

    assert res.merged is False
    assert res.drift_rework_reason != ""
    # Initial attempt + 2 transient retries = 3 attempts total
    assert attempts == 3
    assert len(sleeps) > 0
