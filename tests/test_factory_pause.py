"""Tests for global factory pause/resume across in-progress runs, turns, verification, daemon, and UI API."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from vibefab.config import (
    FactoryConfig,
    GuardrailsConfig,
    ParallelExecutionConfig,
    RoleModelConfig,
    TargetRepoCommands,
    TargetRepoConfig,
)
from vibefab.coordination import (
    FactoryPauseController,
    ResumeCheckpointBox,
    RunCancelledError,
    RunSuspendedError,
    check_pause_or_cancel,
    get_current_execution_control,
    run_execution_control,
)
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.llm import LLMResponse, ToolCallRequest, run_bounded_tool_loop
from vibefab.models import (
    CommandEvidence,
    RoleName,
    RunSummary,
    StatusLabel,
    TokenUsage,
)
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.pause_store import PauseStore
from vibefab.roles.runner import _run_deterministic_checks
from vibefab.safety import CostBudgetTracker
from vibefab.ui.demo import create_demo_runtime
from vibefab.ui.runtime import FactoryRuntimeManager
from vibefab.ui.server import create_app
from vibefab.workspace.base import WorkspaceHandle
from vibefab.workspace.git_worktree import GitWorktreeRunner, prune_orphaned_worktrees


def _wait_until(predicate: Any, *, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def test_pause_controller_parks_multiple_workers_and_cancels_one_without_resuming_others() -> None:
    controller = FactoryPauseController()
    assert controller.snapshot()["state"] == "active"

    events: list[dict[str, Any]] = []
    entered_1 = threading.Event()
    entered_2 = threading.Event()
    done_1 = threading.Event()
    done_2 = threading.Event()
    cancel_1 = threading.Event()
    cancel_2 = threading.Event()
    outcomes: dict[str, str] = {}

    controller.pause(reason="GPU needed for local benchmark")
    assert controller.snapshot(active_run_ids=["run-1", "run-2"])["state"] == "pausing"

    def _worker(
        rid: str,
        issue_num: int,
        entered: threading.Event,
        done: threading.Event,
        cancel_ev: threading.Event,
    ) -> None:
        def _on_ev(ev: dict[str, Any]) -> None:
            events.append(ev)
            if ev["type"] == "run_paused":
                entered.set()

        try:
            controller.wait_if_paused(
                run_id=rid,
                issue_number=issue_num,
                stage="build",
                detail=f"Paused before turn 4/20 ({rid})",
                cancel_event=cancel_ev,
                on_event=_on_ev,
            )
            outcomes[rid] = "resumed"
        except RunCancelledError:
            outcomes[rid] = "cancelled"
        finally:
            done.set()

    t1 = threading.Thread(target=_worker, args=("run-1", 10, entered_1, done_1, cancel_1), daemon=True)
    t2 = threading.Thread(target=_worker, args=("run-2", 11, entered_2, done_2, cancel_2), daemon=True)
    t1.start()
    t2.start()

    assert entered_1.wait(timeout=3.0)
    assert entered_2.wait(timeout=3.0)

    snap = controller.snapshot(active_run_ids=["run-1", "run-2"])
    assert snap["paused"] is True
    assert snap["state"] == "paused"
    assert snap["paused_count"] == 2
    assert snap["in_flight_count"] == 0
    assert set(snap["paused_run_ids"]) == {"run-1", "run-2"}

    # Cancelling run-1 wakes ONLY run-1; run-2 must stay cleanly parked!
    cancel_1.set()
    controller.wake_all()
    assert done_1.wait(timeout=3.0)
    assert outcomes["run-1"] == "cancelled"
    assert not done_2.is_set()

    snap_mid = controller.snapshot(active_run_ids=["run-2"])
    assert snap_mid["state"] == "paused"
    assert snap_mid["paused_run_ids"] == ["run-2"]

    # Resuming wakes run-2 cleanly
    controller.resume()
    assert done_2.wait(timeout=3.0)
    assert outcomes["run-2"] == "resumed"
    assert controller.snapshot()["state"] == "active"
    assert any(ev["type"] == "run_resumed" and ev["run_id"] == "run-2" for ev in events)


def test_budget_tracker_freezes_wall_clock_during_pause() -> None:
    now = [100.0]
    guardrails = GuardrailsConfig(max_wall_time_seconds=60)
    budget = CostBudgetTracker(guardrails, clock=lambda: now[0])

    # 30s active work
    now[0] = 130.0
    assert budget.elapsed_seconds == pytest.approx(30.0)
    budget.check()

    # Pause for 500s — well beyond max_wall_time_seconds=60!
    budget.enter_pause()
    now[0] = 630.0
    assert budget.elapsed_seconds == pytest.approx(30.0)
    assert budget.total_paused_seconds == pytest.approx(500.0)
    budget.check()  # Must NOT raise!

    paused_dur = budget.exit_pause()
    assert paused_dur == pytest.approx(500.0)
    assert budget.elapsed_seconds == pytest.approx(30.0)

    # 20s more active work -> total active 50s (< 60s)
    now[0] = 650.0
    assert budget.elapsed_seconds == pytest.approx(50.0)
    budget.check()

    # 15s more active work -> total active 65s (> 60s) -> exceeds budget
    now[0] = 665.0
    assert budget.elapsed_seconds == pytest.approx(65.0)
    with pytest.raises(Exception, match="Wall-clock time cap exceeded"):
        budget.check()


def test_run_bounded_tool_loop_pauses_between_turns_preserving_full_context() -> None:
    """When paused during turn 1, turn 1 finishes cleanly and parks before turn 2 with full messages intact."""
    controller = FactoryPauseController()
    turn1_done = threading.Event()
    paused_at_turn2 = threading.Event()
    turn2_seen_messages: list[dict[str, Any]] = []
    tool_calls_executed: list[str] = []

    class _FakeToolbox:
        allowed_tools = ("read_file",)
        file_mutation_count = 0

        def schemas(self) -> list[dict[str, Any]]:
            return [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]

        def execute(self, tool_name: str, arguments: dict[str, Any] | str) -> str:
            tool_calls_executed.append(tool_name)
            return "file content: hello world"

    class _TwoTurnGateway:
        def __init__(self) -> None:
            self.calls = 0

        def complete(
            self,
            role: RoleName,
            model_config: RoleModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            self.calls += 1
            if self.calls == 1:
                # Request pause while turn 1 is completing!
                controller.pause(reason="mid-turn pause")
                turn1_done.set()
                return LLMResponse(
                    content="Inspecting file",
                    tool_calls=[
                        ToolCallRequest(id="tc-1", name="read_file", arguments={"path": "a.py"})
                    ],
                    usage=TokenUsage(prompt_tokens=100, completion_tokens=20),
                )
            turn2_seen_messages.extend(messages)
            return LLMResponse(
                content='{"summary": "all done"}',
                tool_calls=[],
                usage=TokenUsage(prompt_tokens=150, completion_tokens=30),
            )

    emitted: list[dict[str, Any]] = []

    def _on_ev(ev: dict[str, Any]) -> None:
        emitted.append(ev)
        if ev.get("type") == "run_paused":
            paused_at_turn2.set()

    budget = CostBudgetTracker(GuardrailsConfig(max_wall_time_seconds=300))
    result_box: dict[str, Any] = {}

    def _run_loop() -> None:
        with run_execution_control(
            run_id="run-ctx-1",
            issue_number=42,
            pause_controller=controller,
            budget=budget,
            on_event=_on_ev,
        ):
            content, messages, usage = run_bounded_tool_loop(
                gateway=_TwoTurnGateway(),
                role=RoleName.BUILD,
                model_config=RoleModelConfig(model="local/test", max_tool_steps=6),
                system_prompt="You are a builder.",
                user_prompt="Build the feature.",
                budget=budget,
                toolbox=_FakeToolbox(),  # type: ignore[arg-type]
                on_event=_on_ev,
            )
            result_box["content"] = content
            result_box["messages"] = messages
            result_box["usage"] = usage

    t = threading.Thread(target=_run_loop, daemon=True)
    t.start()

    assert turn1_done.wait(timeout=3.0)
    assert paused_at_turn2.wait(timeout=3.0)

    # Parked before tool execution of turn 1 with assistant_msg preserved; turn 2 has NOT run yet.
    assert tool_calls_executed == []
    assert turn2_seen_messages == []
    snap = controller.snapshot(active_run_ids=["run-ctx-1"])
    assert snap["state"] == "paused"
    assert snap["paused_count"] == 1

    # Resume -> tool call executes and turn 2 receives complete prior conversation!
    controller.resume()
    t.join(timeout=5.0)
    assert not t.is_alive()

    assert tool_calls_executed == ["read_file"]
    assert result_box["content"] == '{"summary": "all done"}'
    roles_seen_by_turn2 = [m["role"] for m in turn2_seen_messages]
    assert roles_seen_by_turn2 == ["system", "user", "assistant", "tool"]
    assert turn2_seen_messages[-1]["content"] == "file content: hello world"
    assert any(ev.get("type") == "run_resumed" for ev in emitted)


def test_deterministic_checks_pause_between_commands(tmp_path: Path) -> None:
    controller = FactoryPauseController()
    ran_commands: list[str] = []
    paused_ev = threading.Event()

    class _FakeWorkspace:
        def run_command(
            self,
            handle: WorkspaceHandle,
            command: str,
            name: str,
            timeout_seconds: int = 300,
        ) -> CommandEvidence:
            ran_commands.append(name)
            if name == "lint":
                # Engage pause while lint is running; lint finishes, test must wait!
                controller.pause()
            return CommandEvidence(
                name=name,
                command=command,
                exit_code=0,
                stdout="ok",
                stderr="",
                duration_seconds=0.05,
            )

        def find_unresolved_conflicts(self, handle: WorkspaceHandle) -> list[str]:
            return []

    target_cfg = TargetRepoConfig(
        stack="python",
        commands=TargetRepoCommands(lint="ruff check .", test="pytest -q"),
    )
    handle = WorkspaceHandle(
        issue_number=7,
        branch_name="vibefab/issue-7",
        base_branch="main",
        worktree_path=tmp_path,
        is_rework=False,
    )

    def _on_ev(ev: dict[str, Any]) -> None:
        if ev.get("type") == "run_paused":
            paused_ev.set()

    out_box: dict[str, Any] = {}

    def _worker() -> None:
        with run_execution_control(
            run_id="run-qa-7",
            issue_number=7,
            pause_controller=controller,
            on_event=_on_ev,
        ):
            ev_list, failures, _, passed = _run_deterministic_checks(
                workspace=_FakeWorkspace(),  # type: ignore[arg-type]
                handle=handle,
                target_config=target_cfg,
                timeout=30,
                role=RoleName.QA_TESTER,
                event_prefix="qa_command",
                on_event=_on_ev,
            )
            out_box["passed"] = passed
            out_box["names"] = [e.name for e in ev_list]
            out_box["failures"] = failures

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

    assert paused_ev.wait(timeout=3.0)
    assert ran_commands == ["lint"]

    controller.resume()
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert ran_commands == ["lint", "test"]
    assert out_box["passed"] is True
    assert out_box["names"] == ["lint", "test"]


def test_ui_runtime_pause_blocks_new_work_parks_parallel_runs_and_resumes_cleanly(
    tmp_path: Path,
) -> None:
    """End-to-end test of REST API + FactoryRuntimeManager pause/resume with parallel runs & daemon."""
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    for num in (1, 2, 3):
        github.create_issue(
            title=f"Story #{num}",
            body="## Acceptance Criteria\n- works",
            labels=[StatusLabel.READY.value, "priority:p1"],
            number=num,
        )

    config = FactoryConfig(
        target_repo="acme/demo",
        state_dir=tmp_path / "state",
        poll_interval_seconds=2,
        parallel=ParallelExecutionConfig(
            enabled=True,
            max_parallel_issues=2,
            max_local_llm_workers=2,
            spawn_cooldown_seconds=0.0,
        ),
    )

    step1_entered: dict[int, threading.Event] = {1: threading.Event(), 2: threading.Event()}
    allow_turn1_finish = threading.Event()
    step2_completed: list[int] = []
    dispatched_issues: list[int] = []

    def _custom_runner(
        issue_number: int | None,
        force_rework: bool,
        profile: str,
        emit: Any,
    ) -> RunSummary | None:
        assert issue_number is not None
        dispatched_issues.append(issue_number)
        rid = f"run-issue-{issue_number}"
        emit(
            {
                "type": "run_started",
                "run_id": rid,
                "issue_number": issue_number,
                "issue_title": f"Story #{issue_number}",
                "branch_name": f"vibefab/issue-{issue_number}",
                "profile": profile,
            }
        )
        emit(
            {
                "type": "stage_started",
                "run_id": rid,
                "issue_number": issue_number,
                "stage": "build",
            }
        )
        if issue_number in step1_entered:
            step1_entered[issue_number].set()
            # Stay mid-turn until test verifies pausing state and releases turn 1
            allow_turn1_finish.wait(timeout=5.0)
        check_pause_or_cancel(
            stage="build",
            detail=f"Paused before turn 2/5 (issue #{issue_number})",
            run_id=rid,
            issue_number=issue_number,
            on_event=emit,
        )
        step2_completed.append(issue_number)
        github.set_status_label(issue_number, StatusLabel.DONE)
        summary = RunSummary(
            run_id=rid,
            target_repo="acme/demo",
            issue_number=issue_number,
            issue_title=f"Story #{issue_number}",
            is_rework=force_rework,
            final_status=StatusLabel.DONE,
            branch_name=f"vibefab/issue-{issue_number}",
        )
        emit({"type": "run_finished", "run_id": rid, "summary": summary.model_dump(mode="json")})
        return summary

    runtime = FactoryRuntimeManager(
        config=config,
        github=github,
        custom_runner=_custom_runner,
    )
    app = create_app(runtime)
    client = TestClient(app)

    try:
        # Start daemon — it dispatches issues #1 and #2 in parallel (max_parallel_issues=2).
        r_start = client.post("/api/actions/daemon/start", json={})
        assert r_start.status_code == 200
        assert step1_entered[1].wait(timeout=4.0)
        assert step1_entered[2].wait(timeout=4.0)

        # Pause the entire factory while both runs are mid-turn!
        r_pause = client.post("/api/actions/pause", json={"reason": "Taking a break"})
        assert r_pause.status_code == 200
        pause_payload = r_pause.json()
        assert pause_payload["paused"] is True
        assert pause_payload["state"] == "pausing"
        assert pause_payload["in_flight_count"] == 2
        assert pause_payload["paused_count"] == 0

        # Let both runs finish their active turn so they park at the pause gate.
        allow_turn1_finish.set()

        # Wait for both active runs to park cleanly at their turn boundary.
        assert _wait_until(
            lambda: client.get("/api/actions/pause").json()["state"] == "paused"
            and client.get("/api/actions/pause").json()["paused_count"] == 2,
            timeout=4.0,
        )

        # Neither run has moved past the pause point, and issue #3 was NOT dispatched!
        assert step2_completed == []
        assert 3 not in dispatched_issues

        # Runtime state reflects paused daemon + paused runs + busy summarizer deferral.
        rt_state = runtime.get_runtime_state()
        assert rt_state["daemon"]["running"] is True
        assert rt_state["daemon"]["paused"] is True
        assert rt_state["pause"]["state"] == "paused"
        assert runtime.is_worker_busy() is True
        assert all(r["paused"] is True for r in rt_state["active_runs"])

        # All new work actions MUST be rejected with 409 while paused!
        assert client.post("/api/actions/run-next", json={}).status_code == 409
        assert client.post("/api/actions/run-issue", json={"issue_number": 3}).status_code == 409
        assert client.post("/api/actions/run-uat", json={"issue_number": 3}).status_code == 409
        assert (
            client.post("/api/actions/resolve-block", json={"issue_number": 3}).status_code == 409
        )

        # Resume the factory -> parked runs #1 and #2 finish AND daemon dispatches issue #3!
        r_resume = client.post("/api/actions/resume")
        assert r_resume.status_code == 200
        assert r_resume.json()["paused"] is False

        assert _wait_until(lambda: sorted(step2_completed) == [1, 2, 3], timeout=6.0)
        assert sorted(dispatched_issues) == [1, 2, 3]
    finally:
        runtime.close()


def test_webhook_auto_run_and_daemon_start_blocked_while_paused(tmp_path: Path) -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    app = create_app(runtime)
    client = TestClient(app)
    try:
        # Pause while idle -> daemon start and manual runs must be rejected with 409
        res = client.post("/api/actions/pause", json={"reason": "maintenance"})
        assert res.status_code == 200
        assert res.json()["state"] == "paused"
        assert res.json()["active_count"] == 0

        assert client.post("/api/actions/daemon/start", json={}).status_code == 409
        assert client.post("/api/actions/run-next", json={}).status_code == 409

        # Configure webhook secret + auto_run and verify webhook refreshes board WITHOUT starting runs
        secret = "test-webhook-secret"
        runtime.config.github.webhook_secret = secret
        runtime.config.github.webhook_auto_run = True
        body = json.dumps(
            {
                "action": "labeled",
                "repository": {"full_name": runtime.config.target_repo},
                "issue": {"number": 5, "title": "Webhook test"},
            }
        ).encode("utf-8")
        sig = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

        wh_res = runtime.handle_github_webhook(
            event_name="issues",
            raw_body=body,
            signature=sig,
            delivery_id="deliv-1",
        )
        assert wh_res["ok"] is True
        assert wh_res["board_refreshed"] is True
        assert wh_res["daemon_woken"] is False
        assert wh_res["auto_run_started"] is False

        # Resume -> daemon start works again
        res_resume = client.post("/api/actions/resume")
        assert res_resume.status_code == 200
        assert res_resume.json()["state"] == "active"
    finally:
        runtime.close()


def test_orchestrator_daemon_pauses_dispatch_and_resumes(tmp_path: Path) -> None:
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        title="Queued story",
        body="## Acceptance Criteria\n- done",
        labels=[StatusLabel.READY.value],
        number=1,
    )
    config = FactoryConfig(
        target_repo="acme/demo",
        state_dir=tmp_path / "state",
        poll_interval_seconds=1,
    )
    orch = FactoryOrchestrator(config=config, github=github)
    executed: list[int] = []

    def _fake_exec(
        candidate: Any,
        *,
        run_id: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RunSummary:
        del cancel_event
        executed.append(candidate.issue_number)
        github.set_status_label(candidate.issue_number, StatusLabel.DONE)
        return RunSummary(
            run_id=run_id or "run-1",
            target_repo="acme/demo",
            issue_number=candidate.issue_number,
            issue_title="Queued story",
            is_rework=False,
            final_status=StatusLabel.DONE,
            branch_name="vibefab/issue-1",
        )

    orch._execute_candidate = _fake_exec  # type: ignore[method-assign]
    orch.pause(reason="start paused")

    stop_ev = threading.Event()
    t = threading.Thread(
        target=orch.run_daemon,
        kwargs={"max_polls": 1, "stop_event": stop_ev, "sleep_fn": lambda _s: None},
        daemon=True,
    )
    t.start()

    # While paused, nothing is dispatched
    time.sleep(0.25)
    assert executed == []
    assert t.is_alive()

    # Resume -> issue #1 executes and daemon completes its 1 poll
    orch.resume()
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert executed == [1]


# ---------------------------------------------------------------------------
# Restart-survival tests (durable pause across full server restarts)
# ---------------------------------------------------------------------------


def test_idle_pause_survives_server_restart(tmp_path: Path) -> None:
    """Idle paused state persists to disk and remains paused (blocking new work) after restart."""
    state_dir = tmp_path / "state"
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        title="Story #1",
        body="## Acceptance Criteria\n- works",
        labels=[StatusLabel.READY.value],
        number=1,
    )

    def _make_runtime() -> FactoryRuntimeManager:
        cfg = FactoryConfig(target_repo="acme/demo", state_dir=state_dir)
        return FactoryRuntimeManager(config=cfg, github=github)

    rt1 = _make_runtime()
    try:
        c1 = TestClient(create_app(rt1))
        r_pause = c1.post("/api/actions/pause", json={"reason": "Overnight maintenance"})
        assert r_pause.status_code == 200
        assert r_pause.json()["state"] == "paused"
        assert (state_dir / "pause_state.json").exists()
    finally:
        rt1.close()

    # Simulate full server restart with a brand-new FactoryRuntimeManager on the same state_dir.
    rt2 = _make_runtime()
    try:
        c2 = TestClient(create_app(rt2))
        pause_after_restart = c2.get("/api/actions/pause").json()
        assert pause_after_restart["paused"] is True
        assert pause_after_restart["state"] == "paused"
        assert pause_after_restart["reason"] == "Overnight maintenance"
        assert rt2.get_runtime_state()["pause"]["state"] == "paused"

        # New work dispatch remains blocked after restart until explicitly resumed!
        assert c2.post("/api/actions/run-next", json={}).status_code == 409
        assert c2.post("/api/actions/run-issue", json={"issue_number": 1}).status_code == 409
        assert c2.post("/api/actions/daemon/start", json={}).status_code == 409

        # Resume unlocks the factory and persists unpaused state.
        r_res = c2.post("/api/actions/resume")
        assert r_res.status_code == 200
        assert r_res.json()["paused"] is False
        assert r_res.json()["state"] == "active"
    finally:
        rt2.close()

    # Restart a third time -> stays active (not paused).
    rt3 = _make_runtime()
    try:
        assert rt3.get_pause_state()["paused"] is False
        assert rt3.get_pause_state()["state"] == "active"
    finally:
        rt3.close()


def test_parallel_active_runs_and_daemon_survive_server_restart_and_resume(tmp_path: Path) -> None:
    """Parked parallel runs and a running daemon survive server restart and resume automatically."""
    state_dir = tmp_path / "state"
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    for num in (1, 2, 3):
        github.create_issue(
            title=f"Story #{num}",
            body="## Acceptance Criteria\n- works",
            labels=[StatusLabel.READY.value, "priority:p1"],
            number=num,
        )

    step1_entered: dict[int, threading.Event] = {1: threading.Event(), 2: threading.Event()}
    allow_turn1_finish = threading.Event()
    completed_after_resume: list[int] = []
    started_invocations: list[tuple[int, str]] = []

    def _make_runner(phase_tag: str) -> Any:
        def _runner(
            issue_number: int | None,
            force_rework: bool,
            profile: str,
            emit: Any,
        ) -> RunSummary | None:
            assert issue_number is not None
            started_invocations.append((issue_number, phase_tag))
            rid = f"run-issue-{issue_number}"
            emit(
                {
                    "type": "run_started",
                    "run_id": rid,
                    "issue_number": issue_number,
                    "issue_title": f"Story #{issue_number}",
                    "branch_name": f"vibefab/issue-{issue_number}",
                    "profile": profile,
                }
            )
            emit(
                {
                    "type": "stage_started",
                    "run_id": rid,
                    "issue_number": issue_number,
                    "stage": "build",
                }
            )
            if phase_tag == "before_restart" and issue_number in step1_entered:
                step1_entered[issue_number].set()
                allow_turn1_finish.wait(timeout=5.0)
            check_pause_or_cancel(
                stage="build",
                detail=f"Paused before turn 2/5 (issue #{issue_number})",
                run_id=rid,
                issue_number=issue_number,
                on_event=emit,
                turn_checkpoint_fn=lambda: {
                    "checkpoint_kind": "custom_test",
                    "issue_number": issue_number,
                    "turn": 2,
                },
            )
            completed_after_resume.append(issue_number)
            github.set_status_label(issue_number, StatusLabel.DONE)
            summary = RunSummary(
                run_id=rid,
                target_repo="acme/demo",
                issue_number=issue_number,
                issue_title=f"Story #{issue_number}",
                is_rework=force_rework,
                final_status=StatusLabel.DONE,
                branch_name=f"vibefab/issue-{issue_number}",
            )
            emit({"type": "run_finished", "run_id": rid, "summary": summary.model_dump(mode="json")})
            return summary

        return _runner

    def _make_cfg() -> FactoryConfig:
        return FactoryConfig(
            target_repo="acme/demo",
            state_dir=state_dir,
            poll_interval_seconds=2,
            parallel=ParallelExecutionConfig(
                enabled=True,
                max_parallel_issues=2,
                max_local_llm_workers=2,
                spawn_cooldown_seconds=0.0,
            ),
        )

    # Server Process #1: start daemon, let issues #1 and #2 enter mid-turn, pause, and shut down.
    rt1 = FactoryRuntimeManager(
        config=_make_cfg(),
        github=github,
        custom_runner=_make_runner("before_restart"),
    )
    c1 = TestClient(create_app(rt1))
    try:
        assert c1.post("/api/actions/daemon/start", json={}).status_code == 200
        assert step1_entered[1].wait(timeout=4.0)
        assert step1_entered[2].wait(timeout=4.0)

        assert c1.post("/api/actions/pause", json={"reason": "Server reboot"}).status_code == 200
        allow_turn1_finish.set()
        assert _wait_until(
            lambda: c1.get("/api/actions/pause").json()["state"] == "paused"
            and c1.get("/api/actions/pause").json()["paused_count"] == 2,
            timeout=4.0,
        )
        assert completed_after_resume == []
    finally:
        # Clean shutdown while paused MUST suspend runs, NOT cancel or lose them!
        rt1.close()

    # Disk state retains paused flag, daemon_was_running, and both runs + checkpoints.
    persisted = PauseStore(state_dir).load()
    assert persisted["paused"] is True
    assert persisted["daemon_was_running"] is True
    assert set(persisted["paused_runs"].keys()) == {"run-issue-1", "run-issue-2"}
    assert PauseStore(state_dir).load_turn_checkpoint("run-issue-1") == {
        "checkpoint_kind": "custom_test",
        "issue_number": 1,
        "turn": 2,
    }

    # Server Process #2: brand-new FactoryRuntimeManager hydrates paused state immediately!
    rt2 = FactoryRuntimeManager(
        config=_make_cfg(),
        github=github,
        custom_runner=_make_runner("after_restart"),
    )
    c2 = TestClient(create_app(rt2))
    try:
        state2 = rt2.get_runtime_state()
        assert state2["pause"]["paused"] is True
        assert state2["pause"]["state"] == "paused"
        assert state2["pause"]["paused_count"] == 2
        assert state2["daemon"]["paused"] is True
        restored_ids = {r["run_id"] for r in state2["active_runs"]}
        assert restored_ids == {"run-issue-1", "run-issue-2"}
        assert all(r["paused"] is True for r in state2["active_runs"])
        assert c2.post("/api/actions/run-issue", json={"issue_number": 3}).status_code == 409

        # Resume -> relaunches issues #1 and #2 AND automatically restarts daemon to pick up #3!
        r_res = c2.post("/api/actions/resume")
        assert r_res.status_code == 200
        assert r_res.json()["paused"] is False

        assert _wait_until(lambda: sorted(completed_after_resume) == [1, 2, 3], timeout=8.0)
        assert _wait_until(lambda: len(PauseStore(state_dir).list_paused_runs()) == 0, timeout=4.0)
        assert rt2.get_runtime_state()["daemon"]["running"] is True
    finally:
        rt2.close()


def test_tool_loop_mid_turn_checkpoint_survives_server_restart(tmp_path: Path) -> None:
    """Mid-tool pause persists messages/usage to disk; after restart, tool runs and turn 2 sees full context."""
    store = PauseStore(tmp_path / "state")
    ctrl1 = FactoryPauseController()
    paused_ev = threading.Event()
    tool_calls_phase1: list[str] = []
    tool_calls_phase2: list[str] = []
    turn2_messages: list[dict[str, Any]] = []

    class _FakeToolbox:
        allowed_tools = ("read_file",)
        file_mutation_count = 0

        def __init__(self, sink: list[str]) -> None:
            self._sink = sink

        def schemas(self) -> list[dict[str, Any]]:
            return [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]

        def execute(self, tool_name: str, arguments: dict[str, Any] | str) -> str:
            self._sink.append(f"{tool_name}:{arguments}")
            return "file content: persisted secret"

    class _Phase1Gateway:
        def __init__(self) -> None:
            self.calls = 0

        def complete(
            self,
            role: RoleName,
            model_config: RoleModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            self.calls += 1
            ctrl1.pause(reason="restart mid-tool")
            return LLMResponse(
                content="Need to inspect file first",
                tool_calls=[
                    ToolCallRequest(id="tc-1", name="read_file", arguments={"path": "main.py"})
                ],
                usage=TokenUsage(prompt_tokens=120, completion_tokens=30),
            )

    class _Phase2Gateway:
        def __init__(self) -> None:
            self.calls = 0

        def complete(
            self,
            role: RoleName,
            model_config: RoleModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            self.calls += 1
            turn2_messages.extend(messages)
            return LLMResponse(
                content='{"summary": "resumed after restart"}',
                tool_calls=[],
                usage=TokenUsage(prompt_tokens=200, completion_tokens=40),
            )

    budget1 = CostBudgetTracker(GuardrailsConfig(max_wall_time_seconds=300))
    suspended_caught = [False]

    def _saver(stage: str, detail: str, turn_cp: dict[str, Any] | None) -> None:
        store.upsert_paused_run(
            "run-loop-1",
            {"kind": "issue", "issue_number": 9, "stage": stage, "detail": detail},
            turn_checkpoint=turn_cp,
        )

    def _on_ev(ev: dict[str, Any]) -> None:
        if ev.get("type") == "run_paused":
            paused_ev.set()

    gw1 = _Phase1Gateway()

    def _worker1() -> None:
        try:
            with run_execution_control(
                run_id="run-loop-1",
                issue_number=9,
                pause_controller=ctrl1,
                budget=budget1,
                on_event=_on_ev,
                checkpoint_saver=_saver,
            ):
                run_bounded_tool_loop(
                    gateway=gw1,
                    role=RoleName.BUILD,
                    model_config=RoleModelConfig(model="local/test", max_tool_steps=6),
                    system_prompt="You are a builder.",
                    user_prompt="Implement feature X.",
                    budget=budget1,
                    toolbox=_FakeToolbox(tool_calls_phase1),  # type: ignore[arg-type]
                    on_event=_on_ev,
                )
        except RunSuspendedError:
            suspended_caught[0] = True

    t1 = threading.Thread(target=_worker1, daemon=True)
    t1.start()
    assert paused_ev.wait(timeout=3.0)
    assert tool_calls_phase1 == []

    # Simulate server shutdown while paused
    ctrl1.suspend_for_shutdown()
    t1.join(timeout=3.0)
    assert not t1.is_alive()
    assert suspended_caught[0] is True
    assert gw1.calls == 1
    assert tool_calls_phase1 == []

    # Simulate fresh process after restart: load checkpoint from disk and resume!
    saved_cp = store.load_turn_checkpoint("run-loop-1")
    assert saved_cp is not None
    assert saved_cp["checkpoint_kind"] == "tool_loop"
    assert saved_cp["phase"] == "before_tool"

    ctrl2 = FactoryPauseController()
    budget2 = CostBudgetTracker(GuardrailsConfig(max_wall_time_seconds=300))
    budget2.restore_state(budget1.snapshot_state())
    gw2 = _Phase2Gateway()

    with run_execution_control(
        run_id="run-loop-1",
        issue_number=9,
        pause_controller=ctrl2,
        budget=budget2,
        resume_checkpoint=ResumeCheckpointBox(saved_cp),
    ):
        content, messages, usage = run_bounded_tool_loop(
            gateway=gw2,
            role=RoleName.BUILD,
            model_config=RoleModelConfig(model="local/test", max_tool_steps=6),
            system_prompt="You are a builder.",
            user_prompt="Implement feature X.",
            budget=budget2,
            toolbox=_FakeToolbox(tool_calls_phase2),  # type: ignore[arg-type]
        )

    assert gw2.calls == 1
    assert len(tool_calls_phase2) == 1
    assert "read_file" in tool_calls_phase2[0]
    assert [m["role"] for m in turn2_messages] == ["system", "user", "assistant", "tool"]
    assert turn2_messages[-1]["content"] == "file content: persisted secret"
    assert content == '{"summary": "resumed after restart"}'
    assert usage.prompt_tokens == 320
    assert usage.completion_tokens == 70
    assert budget2.usage.prompt_tokens == 320


def test_deterministic_checks_survive_server_restart_without_rerunning_passed_commands(
    tmp_path: Path,
) -> None:
    """After suspending between lint and test, restart resumes directly at test with lint evidence preserved."""
    store = PauseStore(tmp_path / "state")
    ctrl1 = FactoryPauseController()
    paused_ev = threading.Event()
    phase1_cmds: list[str] = []
    phase2_cmds: list[str] = []

    class _FakeWorkspace:
        def __init__(self, sink: list[str], *, pause_after_lint: bool) -> None:
            self._sink = sink
            self._pause_after_lint = pause_after_lint

        def run_command(
            self,
            handle: WorkspaceHandle,
            command: str,
            name: str,
            timeout_seconds: int = 300,
        ) -> CommandEvidence:
            self._sink.append(name)
            if self._pause_after_lint and name == "lint":
                ctrl1.pause(reason="restart before test")
            return CommandEvidence(
                name=name,
                command=command,
                exit_code=0,
                stdout=f"{name} ok",
                stderr="",
                duration_seconds=0.05,
            )

        def find_unresolved_conflicts(self, handle: WorkspaceHandle) -> list[str]:
            return []

    target_cfg = TargetRepoConfig(
        stack="python",
        commands=TargetRepoCommands(lint="ruff check .", test="pytest -q"),
    )
    handle = WorkspaceHandle(
        issue_number=17,
        branch_name="vibefab/issue-17",
        base_branch="main",
        worktree_path=tmp_path,
        is_rework=False,
    )

    def _saver(stage: str, detail: str, turn_cp: dict[str, Any] | None) -> None:
        store.upsert_paused_run(
            "run-qa-17",
            {"kind": "issue", "issue_number": 17, "stage": stage, "detail": detail},
            turn_checkpoint=turn_cp,
        )

    def _on_ev(ev: dict[str, Any]) -> None:
        if ev.get("type") == "run_paused":
            paused_ev.set()

    suspended_caught = [False]

    def _worker1() -> None:
        try:
            with run_execution_control(
                run_id="run-qa-17",
                issue_number=17,
                pause_controller=ctrl1,
                on_event=_on_ev,
                checkpoint_saver=_saver,
            ):
                _run_deterministic_checks(
                    workspace=_FakeWorkspace(phase1_cmds, pause_after_lint=True),  # type: ignore[arg-type]
                    handle=handle,
                    target_config=target_cfg,
                    timeout=30,
                    role=RoleName.QA_TESTER,
                    event_prefix="qa_command",
                    on_event=_on_ev,
                )
        except RunSuspendedError:
            suspended_caught[0] = True

    t1 = threading.Thread(target=_worker1, daemon=True)
    t1.start()
    assert paused_ev.wait(timeout=3.0)
    assert phase1_cmds == ["lint"]

    ctrl1.suspend_for_shutdown()
    t1.join(timeout=3.0)
    assert suspended_caught[0] is True
    assert phase1_cmds == ["lint"]

    # Restart and resume: lint MUST NOT re-run; only test runs!
    saved_cp = store.load_turn_checkpoint("run-qa-17")
    assert saved_cp is not None
    assert saved_cp["checkpoint_kind"] == "deterministic_checks"
    assert saved_cp["next_index"] == 2

    with run_execution_control(
        run_id="run-qa-17",
        issue_number=17,
        pause_controller=FactoryPauseController(),
        resume_checkpoint=ResumeCheckpointBox(saved_cp),
    ):
        ev_list, failures, _, passed = _run_deterministic_checks(
            workspace=_FakeWorkspace(phase2_cmds, pause_after_lint=False),  # type: ignore[arg-type]
            handle=handle,
            target_config=target_cfg,
            timeout=30,
            role=RoleName.QA_TESTER,
            event_prefix="qa_command",
        )

    assert phase2_cmds == ["test"]
    assert passed is True
    assert failures == []
    assert [e.name for e in ev_list] == ["lint", "test"]


def _init_local_bare_git_repo(tmp_path: Path) -> Path:
    """Create a minimal local bare git remote with a Python project for end-to-end worktree tests."""
    bare = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=seed, check=True)
    subprocess.run(["git", "config", "user.email", "bot@example.com"], cwd=seed, check=True)
    (seed / "app.py").write_text("def greet() -> str:\n    return 'hello'\n", encoding="utf-8")
    (seed / ".vibefab.yml").write_text(
        "stack: python\ncommands:\n  test: \"python3 -c 'import app; assert app.greet() == \\\"hi\\\"'\"\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=seed, check=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed, check=True, capture_output=True)
    return bare


def test_full_langgraph_pipeline_suspends_and_resumes_across_restart_skipping_completed_stages(
    tmp_path: Path,
) -> None:
    """End-to-end restart test: real GitWorktreeRunner + SqliteSaver + PauseStore + run_bounded_tool_loop."""
    bare_repo = _init_local_bare_git_repo(tmp_path)
    state_dir = tmp_path / "state"
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        title="Change greeting to hi",
        body="## Acceptance Criteria\n- greet() returns 'hi'",
        labels=[StatusLabel.READY.value],
        number=5,
    )

    def _make_cfg() -> FactoryConfig:
        cfg = FactoryConfig(
            target_repo="acme/demo",
            repo_clone_url=str(bare_repo),
            state_dir=state_dir,
            guardrails=GuardrailsConfig(
                max_wall_time_seconds=300,
                auto_format_before_lint=False,
                push_checkpoints_to_remote=False,
            ),
        )
        cfg.router.enabled = False
        cfg.external_uat.enabled = False
        cfg.skills.gate_mode = "warn"
        return cfg

    pause_ctrl_1 = FactoryPauseController()
    paused_ev = threading.Event()
    role_calls_phase1: list[str] = []
    role_calls_phase2: list[str] = []

    class _Phase1Gateway:
        def __init__(self) -> None:
            self.build_turns = 0

        def complete(
            self,
            role: RoleName,
            model_config: RoleModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            role_calls_phase1.append(role.value)
            if role in {RoleName.PRODUCT_OWNER, RoleName.SPEC}:
                return LLMResponse(
                    content=json.dumps(
                        {
                            "decision": "proceed",
                            "summary": "Clear spec",
                            "acceptance_criteria": ["greet() returns hi"],
                            "missing_prerequisites": [],
                        }
                    ),
                    usage=TokenUsage(prompt_tokens=50, completion_tokens=20),
                )
            if role in {RoleName.ARCHITECT, RoleName.PLAN}:
                return LLMResponse(
                    content=json.dumps(
                        {
                            "decision": "proceed",
                            "plan_summary": "Update greet() in app.py",
                            "files_to_modify": ["app.py"],
                            "test_plan": ["Run configured test"],
                            "build_brief": ["Change hello to hi in app.py"],
                            "targeted_test_command": "",
                            "build_steps": [],
                            "risk_surfaces": [],
                        }
                    ),
                    usage=TokenUsage(prompt_tokens=60, completion_tokens=25),
                )
            if role in {RoleName.DEVELOPER, RoleName.BUILD}:
                self.build_turns += 1
                # Turn 1 writes app.py and triggers pause right after writing!
                pause_ctrl_1.pause(reason="restart mid-build")
                return LLMResponse(
                    content="Updating app.py",
                    tool_calls=[
                        ToolCallRequest(
                            id="tc-write-1",
                            name="write_file",
                            arguments={
                                "path": "app.py",
                                "content": "def greet() -> str:\n    return 'hi'\n",
                            },
                        )
                    ],
                    usage=TokenUsage(prompt_tokens=100, completion_tokens=40),
                )
            raise AssertionError(f"Unexpected role in phase 1: {role}")

    def _on_ev_1(ev: dict[str, Any]) -> None:
        if ev.get("type") == "run_paused":
            paused_ev.set()

    ws1 = GitWorktreeRunner(
        clone_url=str(bare_repo),
        workspaces_dir=state_dir / "workspaces",
        repo_slug="acme/demo",
    )
    orch1 = FactoryOrchestrator(
        config=_make_cfg(),
        github=github,
        workspace=ws1,
        gateway=_Phase1Gateway(),
        on_event=_on_ev_1,
        pause_controller=pause_ctrl_1,
    )

    run_id = "issue-5-restart-test"
    suspended_ok = [False]

    def _run_phase1() -> None:
        try:
            orch1.run_issue(5, run_id=run_id)
        except RunSuspendedError:
            suspended_ok[0] = True

    t1 = threading.Thread(target=_run_phase1, daemon=True)
    t1.start()
    assert paused_ev.wait(timeout=8.0)

    # Shutdown while paused -> unwind cleanly via RunSuspendedError!
    pause_ctrl_1.suspend_for_shutdown()
    t1.join(timeout=8.0)
    assert not t1.is_alive()
    assert suspended_ok[0] is True
    assert "plan" in role_calls_phase1
    assert "build" in role_calls_phase1

    # Verify durable invariants on disk and GitHub!
    issue_after_suspend = github.get_issue(5)
    assert issue_after_suspend.has_label(StatusLabel.IN_PROGRESS.value)
    store = PauseStore(state_dir)
    saved_runs = store.load()["paused_runs"]
    assert run_id in saved_runs
    saved_meta = saved_runs[run_id]
    wt_path = Path(saved_meta["worktree_path"])
    assert wt_path.is_dir()

    # Startup worktree pruning with protected_worktree_paths MUST preserve the paused worktree!
    prune_orphaned_worktrees(
        state_dir / "workspaces",
        keep_paths=store.protected_worktree_paths(),
    )
    assert wt_path.is_dir()

    # Phase 2 (fresh process after restart): spec & plan MUST NOT re-run; build resumes mid-tool!
    class _Phase2Gateway:
        def complete(
            self,
            role: RoleName,
            model_config: RoleModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            role_calls_phase2.append(role.value)
            if role in {RoleName.PRODUCT_OWNER, RoleName.SPEC, RoleName.ARCHITECT, RoleName.PLAN}:
                raise AssertionError(f"Completed stage {role.value} MUST NOT re-run after restart!")
            if role in {RoleName.DEVELOPER, RoleName.BUILD}:
                # Resumed after write_file tool executed -> confirm assistant + tool messages preserved!
                assert any(m.get("role") == "tool" and m.get("name") == "write_file" for m in messages)
                return LLMResponse(
                    content=json.dumps(
                        {
                            "summary": "Updated greet() to return hi",
                            "files_changed": ["app.py"],
                            "conflicts_resolved": True,
                            "local_checks_passed": True,
                            "notes": "Resumed cleanly",
                        }
                    ),
                    usage=TokenUsage(prompt_tokens=110, completion_tokens=35),
                )
            if role in {RoleName.QA_TESTER, RoleName.TEST}:
                return LLMResponse(
                    content=json.dumps({"decision": "pass", "summary": "Tests pass", "failures": []}),
                    usage=TokenUsage(prompt_tokens=40, completion_tokens=15),
                )
            if role in {RoleName.CODE_REVIEWER, RoleName.CODE_REVIEW}:
                return LLMResponse(
                    content=json.dumps(
                        {
                            "reviewer": "code_review",
                            "decision": "approve",
                            "summary": "Looks good",
                            "findings": [],
                        }
                    ),
                    usage=TokenUsage(prompt_tokens=40, completion_tokens=15),
                )
            if role in {RoleName.INTERNAL_UAT, RoleName.ACCEPT}:
                return LLMResponse(
                    content=json.dumps(
                        {
                            "decision": "accept",
                            "summary": "All criteria met",
                            "criteria_results": [
                                {"criterion": "greet() returns hi", "passed": True, "evidence": "app.py"}
                            ],
                            "alignment_checks": [],
                            "feedback": "",
                        }
                    ),
                    usage=TokenUsage(prompt_tokens=40, completion_tokens=15),
                )
            raise AssertionError(f"Unexpected role in phase 2: {role}")

    ws2 = GitWorktreeRunner(
        clone_url=str(bare_repo),
        workspaces_dir=state_dir / "workspaces",
        repo_slug="acme/demo",
    )
    orch2 = FactoryOrchestrator(
        config=_make_cfg(),
        github=github,
        workspace=ws2,
        gateway=_Phase2Gateway(),
        pause_controller=FactoryPauseController(),
    )
    summary = orch2.run_issue(5, run_id=run_id, resume_metadata=saved_meta)

    assert summary.run_id == run_id
    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert "spec" not in role_calls_phase2
    assert "plan" not in role_calls_phase2
    assert "build" in role_calls_phase2
    assert store.list_paused_runs() == []
    # Budget preserved pre-restart tokens (50+60+100 = 210 prompt) + post-restart tokens!
    assert summary.usage.prompt_tokens >= 320


def test_cancel_single_durably_paused_run_after_restart_leaves_other_paused_runs_intact(
    tmp_path: Path,
) -> None:
    """Cancelling one persisted paused run after restart cleans up only that run and leaves others paused."""
    state_dir = tmp_path / "state"
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    for num in (10, 11):
        github.create_issue(
            title=f"Issue #{num}",
            body="## Acceptance Criteria\n- ok",
            labels=[StatusLabel.IN_PROGRESS.value],
            number=num,
        )

    wt10 = state_dir / "workspaces" / "acme_demo" / "worktrees" / "issue-10"
    wt11 = state_dir / "workspaces" / "acme_demo" / "worktrees" / "issue-11"
    wt10.mkdir(parents=True)
    wt11.mkdir(parents=True)
    (wt10 / "marker.txt").write_text("wt10", encoding="utf-8")
    (wt11 / "marker.txt").write_text("wt11", encoding="utf-8")

    store = PauseStore(state_dir)
    store.set_paused(True, reason="Restart pause test")
    store.upsert_paused_run(
        "issue-10-saved",
        {
            "kind": "issue",
            "issue_number": 10,
            "issue_title": "Issue #10",
            "branch_name": "vibefab/issue-10",
            "is_rework": False,
            "stage": "build",
            "detail": "Paused on build",
            "worktree_path": str(wt10),
        },
        turn_checkpoint={"checkpoint_kind": "tool_loop", "role": "build", "step": 2},
    )
    store.upsert_paused_run(
        "issue-11-saved",
        {
            "kind": "issue",
            "issue_number": 11,
            "issue_title": "Issue #11",
            "branch_name": "vibefab/issue-11",
            "is_rework": False,
            "stage": "build",
            "detail": "Paused on build",
            "worktree_path": str(wt11),
        },
        turn_checkpoint={"checkpoint_kind": "tool_loop", "role": "build", "step": 3},
    )

    resumed_issues: list[int] = []

    def _custom_runner(
        issue_number: int | None,
        force_rework: bool,
        profile: str,
        emit: Any,
    ) -> RunSummary | None:
        assert issue_number is not None
        resumed_issues.append(issue_number)
        return RunSummary(
            run_id=f"issue-{issue_number}-saved",
            target_repo="acme/demo",
            issue_number=issue_number,
            issue_title=f"Issue #{issue_number}",
            is_rework=force_rework,
            final_status=StatusLabel.DONE,
            branch_name=f"vibefab/issue-{issue_number}",
        )

    cfg = FactoryConfig(target_repo="acme/demo", state_dir=state_dir)
    rt = FactoryRuntimeManager(config=cfg, github=github, custom_runner=_custom_runner)
    client = TestClient(create_app(rt))
    try:
        # Both worktrees survived startup prune and both runs hydrated!
        assert wt10.is_dir()
        assert wt11.is_dir()
        assert {r["run_id"] for r in rt.get_runtime_state()["active_runs"]} == {
            "issue-10-saved",
            "issue-11-saved",
        }

        # Cancel ONLY issue-10-saved!
        r_cancel = client.post("/api/runs/issue-10-saved/cancel")
        assert r_cancel.status_code == 200
        assert r_cancel.json()["cancelled"] is True

        # Issue #10 cleaned up & reverted to status:ready; issue #11 untouched and factory still paused!
        assert not wt10.exists()
        assert wt11.is_dir()
        assert github.get_issue(10).has_label(StatusLabel.READY.value)
        assert github.get_issue(11).has_label(StatusLabel.IN_PROGRESS.value)
        assert rt.get_pause_state()["state"] == "paused"
        assert rt.get_pause_state()["paused_run_ids"] == ["issue-11-saved"]
        assert [r["run_id"] for r in rt.get_runtime_state()["active_runs"]] == ["issue-11-saved"]

        # Resume -> ONLY issue #11 relaunches!
        assert client.post("/api/actions/resume").status_code == 200
        assert _wait_until(lambda: resumed_issues == [11], timeout=5.0)
    finally:
        rt.close()


def test_graceful_shutdown_drains_active_runs_and_auto_resumes_on_restart(tmp_path: Path) -> None:
    """SIGTERM while running drains in-flight turns, checkpoints with auto_resume_on_start=True, and auto-resumes on restart."""
    state_dir = tmp_path / "state"
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    for num in (1, 2, 3):
        github.create_issue(
            title=f"Story #{num}",
            body="## Acceptance Criteria\n- ok",
            labels=[StatusLabel.READY.value],
            number=num,
        )

    step1_entered = {1: threading.Event(), 2: threading.Event()}
    allow_turn1_finish = threading.Event()
    completed: list[int] = []

    def _make_runner(phase_tag: str) -> Any:
        def _runner(
            issue_number: int | None,
            force_rework: bool,
            profile: str,
            emit: Any,
        ) -> RunSummary | None:
            assert issue_number is not None
            rid = f"sigterm-issue-{issue_number}"
            github.set_status_label(issue_number, StatusLabel.IN_PROGRESS)
            emit(
                {
                    "type": "run_started",
                    "run_id": rid,
                    "issue_number": issue_number,
                    "issue_title": f"Story #{issue_number}",
                    "branch_name": f"vibefab/issue-{issue_number}",
                    "profile": profile,
                }
            )
            emit(
                {
                    "type": "stage_started",
                    "run_id": rid,
                    "issue_number": issue_number,
                    "stage": "build",
                }
            )
            if phase_tag == "before_sigterm" and issue_number in step1_entered:
                step1_entered[issue_number].set()
                allow_turn1_finish.wait(timeout=5.0)
            check_pause_or_cancel(
                stage="build",
                detail=f"Checkpointed before turn 2 (issue #{issue_number})",
                run_id=rid,
                issue_number=issue_number,
                on_event=emit,
                turn_checkpoint_fn=lambda: {
                    "checkpoint_kind": "sigterm_test",
                    "issue_number": issue_number,
                    "turn": 2,
                },
            )
            completed.append(issue_number)
            github.set_status_label(issue_number, StatusLabel.DONE)
            summary = RunSummary(
                run_id=rid,
                target_repo="acme/demo",
                issue_number=issue_number,
                issue_title=f"Story #{issue_number}",
                is_rework=force_rework,
                final_status=StatusLabel.DONE,
                branch_name=f"vibefab/issue-{issue_number}",
            )
            emit({"type": "run_finished", "run_id": rid, "summary": summary.model_dump(mode="json")})
            return summary

        return _runner

    def _make_cfg() -> FactoryConfig:
        return FactoryConfig(
            target_repo="acme/demo",
            state_dir=state_dir,
            poll_interval_seconds=2,
            parallel=ParallelExecutionConfig(
                enabled=True,
                max_parallel_issues=2,
                max_local_llm_workers=2,
                spawn_cooldown_seconds=0.0,
            ),
        )

    # Server Process #1: daemon actively running 2 workers (NOT manually paused).
    rt1 = FactoryRuntimeManager(
        config=_make_cfg(),
        github=github,
        custom_runner=_make_runner("before_sigterm"),
    )
    c1 = TestClient(create_app(rt1))
    shutdown_result: dict[str, Any] = {}
    try:
        assert c1.post("/api/actions/daemon/start", json={}).status_code == 200
        assert step1_entered[1].wait(timeout=4.0)
        assert step1_entered[2].wait(timeout=4.0)

        # Trigger graceful_shutdown while turn 1 is still in progress.
        def _do_shutdown() -> None:
            shutdown_result.update(
                rt1.graceful_shutdown(
                    reason="Graceful shutdown (SIGTERM)",
                    timeout_seconds=5.0,
                )
            )

        sh_thread = threading.Thread(target=_do_shutdown, daemon=True)
        sh_thread.start()

        # Wait for pause barrier to engage, then let turn 1 finish and hit its checkpoint.
        assert _wait_until(lambda: rt1.get_pause_state()["paused"] is True, timeout=3.0)
        allow_turn1_finish.set()
        sh_thread.join(timeout=6.0)
        assert not sh_thread.is_alive()
    finally:
        rt1.close()

    assert shutdown_result["all_parked"] is True
    assert shutdown_result["auto_resume_on_start"] is True
    assert shutdown_result["suspended_runs"] == 2
    assert shutdown_result["daemon_was_running"] is True
    assert completed == []

    persisted = PauseStore(state_dir).load()
    assert persisted["paused"] is True
    assert persisted["auto_resume_on_start"] is True
    assert persisted["daemon_was_running"] is True
    assert set(persisted["paused_runs"].keys()) == {"sigterm-issue-1", "sigterm-issue-2"}
    assert PauseStore(state_dir).load_turn_checkpoint("sigterm-issue-1") == {
        "checkpoint_kind": "sigterm_test",
        "issue_number": 1,
        "turn": 2,
    }

    # Server Process #2: starts up and AUTOMATICALLY resumes both runs + restarts daemon
    # WITHOUT requiring POST /api/actions/resume!
    rt2 = FactoryRuntimeManager(
        config=_make_cfg(),
        github=github,
        custom_runner=_make_runner("after_restart"),
    )
    try:
        assert _wait_until(lambda: sorted(completed) == [1, 2, 3], timeout=8.0)
        assert _wait_until(lambda: len(PauseStore(state_dir).list_paused_runs()) == 0, timeout=4.0)
        post_disk = PauseStore(state_dir).load()
        assert post_disk["paused"] is False
        assert post_disk["auto_resume_on_start"] is False
        assert rt2.get_runtime_state()["daemon"]["running"] is True
    finally:
        rt2.close()


def test_graceful_shutdown_preserves_manual_pause_without_auto_resume(tmp_path: Path) -> None:
    """SIGTERM while manually paused preserves auto_resume_on_start=False so restart stays paused."""
    state_dir = tmp_path / "state"
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        title="Manual Pause Story",
        body="## Acceptance Criteria\n- ok",
        labels=[StatusLabel.READY.value],
        number=1,
    )

    entered = threading.Event()
    release = threading.Event()
    completed: list[int] = []

    def _runner(
        issue_number: int | None,
        force_rework: bool,
        profile: str,
        emit: Any,
    ) -> RunSummary | None:
        assert issue_number is not None
        rid = f"manual-pause-{issue_number}"
        github.set_status_label(issue_number, StatusLabel.IN_PROGRESS)
        emit(
            {
                "type": "run_started",
                "run_id": rid,
                "issue_number": issue_number,
                "issue_title": "Manual Pause Story",
                "branch_name": f"vibefab/issue-{issue_number}",
                "profile": profile,
            }
        )
        entered.set()
        release.wait(timeout=5.0)
        check_pause_or_cancel(
            stage="build",
            detail="Manually paused mid-build",
            run_id=rid,
            issue_number=issue_number,
            on_event=emit,
        )
        completed.append(issue_number)
        github.set_status_label(issue_number, StatusLabel.DONE)
        summary = RunSummary(
            run_id=rid,
            target_repo="acme/demo",
            issue_number=issue_number,
            issue_title="Manual Pause Story",
            is_rework=force_rework,
            final_status=StatusLabel.DONE,
            branch_name=f"vibefab/issue-{issue_number}",
        )
        emit({"type": "run_finished", "run_id": rid, "summary": summary.model_dump(mode="json")})
        return summary

    cfg = FactoryConfig(target_repo="acme/demo", state_dir=state_dir)
    rt1 = FactoryRuntimeManager(config=cfg, github=github, custom_runner=_runner)
    c1 = TestClient(create_app(rt1))
    try:
        assert c1.post("/api/actions/run-issue", json={"issue_number": 1}).status_code == 200
        assert entered.wait(timeout=4.0)
        # User manually pauses first.
        assert c1.post("/api/actions/pause", json={"reason": "Manual hold"}).status_code == 200
        release.set()
        assert _wait_until(
            lambda: c1.get("/api/actions/pause").json()["state"] == "paused"
            and c1.get("/api/actions/pause").json()["paused_count"] == 1,
            timeout=4.0,
        )
        # Now SIGTERM arrives while manually paused.
        res = rt1.graceful_shutdown(reason="Graceful shutdown (SIGTERM)", timeout_seconds=5.0)
        assert res["auto_resume_on_start"] is False
        assert res["suspended_runs"] == 1
    finally:
        rt1.close()

    disk = PauseStore(state_dir).load()
    assert disk["paused"] is True
    assert disk["auto_resume_on_start"] is False
    assert completed == []

    # Restart MUST remain paused and NOT auto-resume!
    rt2 = FactoryRuntimeManager(config=cfg, github=github, custom_runner=_runner)
    try:
        time.sleep(0.25)
        assert rt2.get_pause_state()["state"] == "paused"
        assert rt2.get_pause_state()["paused_run_ids"] == ["manual-pause-1"]
        assert completed == []
    finally:
        rt2.close()


def test_graceful_shutdown_closes_sse_streams_and_times_out_stuck_worker(tmp_path: Path) -> None:
    """close_sse_streams terminates open /api/stream clients immediately, and stuck workers cancel on timeout."""
    state_dir = tmp_path / "state"
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        title="Hung Worker Story",
        body="## Acceptance Criteria\n- ok",
        labels=[StatusLabel.READY.value],
        number=1,
    )

    stuck_started = threading.Event()
    cancel_seen = threading.Event()

    def _stuck_runner(
        issue_number: int | None,
        force_rework: bool,
        profile: str,
        emit: Any,
    ) -> RunSummary | None:
        assert issue_number is not None
        rid = f"stuck-issue-{issue_number}"
        emit(
            {
                "type": "run_started",
                "run_id": rid,
                "issue_number": issue_number,
                "issue_title": "Hung Worker Story",
                "branch_name": f"vibefab/issue-{issue_number}",
                "profile": profile,
            }
        )
        ctrl = get_current_execution_control()
        stuck_started.set()
        # Simulate a stuck subprocess/worker that ignores pause checkpoints and only exits on cancel_event.
        assert ctrl.cancel_event is not None
        if ctrl.cancel_event.wait(timeout=5.0):
            cancel_seen.set()
            raise RunCancelledError("Cancelled after shutdown timeout")
        return None

    cfg = FactoryConfig(
        target_repo="acme/demo",
        state_dir=state_dir,
        guardrails=GuardrailsConfig(graceful_shutdown_timeout_seconds=1),
    )
    rt = FactoryRuntimeManager(config=cfg, github=github, custom_runner=_stuck_runner)
    app = create_app(rt, sse_heartbeat_interval_seconds=30.0)

    # 1. Open an SSE /api/stream connection and verify close_sse_streams() terminates
    #    the idle stream immediately (long before the 30s heartbeat or runtime.close()).
    async def _verify_sse_closes_fast() -> float:
        async def _trigger_close() -> None:
            while not rt._subscribers:
                await asyncio.sleep(0.01)
            # Allow initial snapshot to be sent before closing the idle SSE stream.
            await asyncio.sleep(0.15)
            rt.close_sse_streams()

        t0 = time.monotonic()
        transport = httpx.ASGITransport(app=app)
        closer = asyncio.create_task(_trigger_close())
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                resp = await client.get("/api/stream")
                assert resp.status_code == 200
                event_types = [
                    str(json.loads(line[len("data: ") :]).get("type"))
                    for line in resp.text.splitlines()
                    if line.startswith("data: ")
                ]
                assert event_types[0] == "snapshot"
                assert "_shutdown" not in event_types
        finally:
            await closer
        return time.monotonic() - t0

    try:
        elapsed = asyncio.run(_verify_sse_closes_fast())
        assert elapsed < 3.0
        assert rt.is_sse_closing is True
        assert rt._subscribers == []

        # 2. Launch a stuck worker and verify graceful_shutdown times out cleanly and sets cancel_event.
        rt.start_run_issue(1)
        assert stuck_started.wait(timeout=4.0)

        t_sh = time.monotonic()
        res = rt.graceful_shutdown(
            reason="Graceful shutdown (SIGTERM)",
            timeout_seconds=0.25,
        )
        sh_elapsed = time.monotonic() - t_sh
        assert res["all_parked"] is False
        assert sh_elapsed < 4.0
        assert cancel_seen.wait(timeout=2.0)
    finally:
        rt.close()


def test_orchestrator_daemon_graceful_shutdown_drain_and_auto_resume_on_restart(
    tmp_path: Path,
) -> None:
    """Standalone FactoryOrchestrator.run_daemon drains active workers on SIGTERM and auto-resumes on restart."""
    state_dir = tmp_path / "state"
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        title="Daemon Story #1",
        body="## Acceptance Criteria\n- ok",
        labels=[StatusLabel.READY.value],
        number=1,
    )

    cfg = FactoryConfig(
        target_repo="acme/demo",
        state_dir=state_dir,
        poll_interval_seconds=1,
        parallel=ParallelExecutionConfig(
            enabled=True,
            max_parallel_issues=2,
            max_local_llm_workers=2,
            spawn_cooldown_seconds=0.0,
        ),
    )

    entered_turn1 = threading.Event()
    release_turn1 = threading.Event()
    resumed_with_metadata: list[dict[str, Any]] = []
    completed_issues: list[int] = []

    def _make_stub_run_issue(orch: FactoryOrchestrator, *, phase: str) -> Any:
        def _fake_run_issue(
            issue_number: int,
            *,
            force_rework: bool = False,
            run_id: str | None = None,
            cancel_event: threading.Event | None = None,
            resume_metadata: dict[str, Any] | None = None,
            **_kwargs: Any,
        ) -> RunSummary:
            rid = run_id or f"daemon-run-{issue_number}"
            store = orch._get_pause_store()
            if resume_metadata is not None:
                resumed_with_metadata.append(dict(resume_metadata))
            github.set_status_label(issue_number, StatusLabel.IN_PROGRESS)

            def _save_cp(stage: str, detail: str, turn_cp: dict[str, Any] | None) -> None:
                if store is not None:
                    store.upsert_paused_run(
                        rid,
                        {
                            "kind": "issue",
                            "issue_number": issue_number,
                            "issue_title": f"Daemon Story #{issue_number}",
                            "branch_name": f"vibefab/issue-{issue_number}",
                            "is_rework": force_rework,
                            "stage": stage,
                            "detail": detail,
                        },
                        turn_checkpoint=turn_cp,
                    )

            with run_execution_control(
                run_id=rid,
                issue_number=issue_number,
                cancel_event=cancel_event,
                pause_controller=orch._get_pause_controller(),
                checkpoint_saver=_save_cp,
            ):
                if phase == "first":
                    entered_turn1.set()
                    release_turn1.wait(timeout=5.0)
                check_pause_or_cancel(
                    stage="build",
                    detail="Checkpointed on daemon SIGTERM",
                    run_id=rid,
                    issue_number=issue_number,
                    turn_checkpoint_fn=lambda: {"checkpoint_kind": "daemon_test", "turn": 2},
                )
            completed_issues.append(issue_number)
            github.set_status_label(issue_number, StatusLabel.DONE)
            return RunSummary(
                run_id=rid,
                target_repo="acme/demo",
                issue_number=issue_number,
                issue_title=f"Daemon Story #{issue_number}",
                is_rework=force_rework,
                final_status=StatusLabel.DONE,
                branch_name=f"vibefab/issue-{issue_number}",
            )

        return _fake_run_issue

    # Daemon process #1: start run_daemon, let worker enter turn 1, then run graceful_shutdown_drain.
    orch1 = FactoryOrchestrator(config=cfg, github=github, pause_controller=FactoryPauseController())
    stub1 = _make_stub_run_issue(orch1, phase="first")

    def _fake_exec_candidate(
        candidate: Any,
        *,
        run_id: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RunSummary:
        return stub1(
            candidate.issue_number,
            force_rework=False,
            run_id=run_id,
            cancel_event=cancel_event,
        )

    orch1._execute_candidate = _fake_exec_candidate  # type: ignore[method-assign]
    stop1 = threading.Event()
    daemon1_thread = threading.Thread(
        target=orch1.run_daemon,
        kwargs={"stop_event": stop1, "sleep_fn": lambda _s: None},
        daemon=True,
    )
    daemon1_thread.start()
    assert entered_turn1.wait(timeout=5.0)

    drain_ok: list[bool] = []

    def _drain() -> None:
        drain_ok.append(
            orch1.graceful_shutdown_drain(
                reason="Graceful shutdown (SIGTERM)",
                timeout_seconds=5.0,
                stop_event=stop1,
            )
        )

    drain_thread = threading.Thread(target=_drain, daemon=True)
    drain_thread.start()
    assert _wait_until(lambda: orch1.get_pause_state()["paused"] is True, timeout=3.0)
    release_turn1.set()
    drain_thread.join(timeout=6.0)
    daemon1_thread.join(timeout=6.0)

    assert drain_ok == [True]
    assert not daemon1_thread.is_alive()
    assert completed_issues == []
    disk = PauseStore(state_dir).load()
    assert disk["paused"] is True
    assert disk["auto_resume_on_start"] is True
    assert len(disk["paused_runs"]) == 1

    # Daemon process #2: fresh FactoryOrchestrator auto-resumes the checkpointed run on startup!
    orch2 = FactoryOrchestrator(config=cfg, github=github, pause_controller=FactoryPauseController())
    orch2.run_issue = _make_stub_run_issue(orch2, phase="second")  # type: ignore[method-assign]
    stop2 = threading.Event()
    daemon2_thread = threading.Thread(
        target=orch2.run_daemon,
        kwargs={"max_polls": 2, "stop_event": stop2, "sleep_fn": lambda _s: None},
        daemon=True,
    )
    daemon2_thread.start()
    assert _wait_until(lambda: completed_issues == [1], timeout=6.0)
    stop2.set()
    daemon2_thread.join(timeout=6.0)

    assert len(resumed_with_metadata) == 1
    assert resumed_with_metadata[0]["issue_number"] == 1
    assert resumed_with_metadata[0]["turn_checkpoint"] == {
        "checkpoint_kind": "daemon_test",
        "turn": 2,
    }
    post_disk = PauseStore(state_dir).load()
    assert post_disk["paused"] is False
    assert post_disk["auto_resume_on_start"] is False
    assert post_disk["paused_runs"] == {}


def test_hydrated_paused_run_reconstructs_completed_stages_from_audit_db(
    tmp_path: Path,
) -> None:
    """When a durably paused run is restored across restart without an embedded `stages` list
    in its snapshot, FactoryRuntimeManager must hydrate completed stages from SQLite role_events
    so earlier stages do not appear pending in Live Monitor."""
    state_dir = tmp_path / "state"
    cfg = FactoryConfig(target_repo="acme/demo", state_dir=state_dir)
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    github.create_issue(
        title="Hydrate stages test",
        body="Body",
        labels=[StatusLabel.IN_PROGRESS.value],
        number=110,
    )

    from vibefab.audit import AuditStore

    audit = AuditStore(cfg.audit_db_path, state_dir / "runs")
    run_id = "issue-110-paused"
    audit.start_run(
        run_id=run_id,
        issue_number=110,
        issue_title="Hydrate stages test",
        is_rework=False,
        branch_name="vibefab/issue-110",
        target_repo="acme/demo",
    )
    for idx, (role, decision) in enumerate(
        [
            (RoleName.SPEC, "proceed"),
            (RoleName.PLAN, "proceed"),
            (RoleName.BUILD, "completed"),
            (RoleName.TEST, "pass"),
        ],
        start=1,
    ):
        audit.record_role_event(
            run_id=run_id,
            role=role,
            model="openai/qwen4:latest",
            iteration=idx,
            decision=decision,
            usage=TokenUsage(prompt_tokens=100, completion_tokens=20),
            transcript=[],
            structured_output={"summary": f"{role.value} ok"},
        )

    store = PauseStore(state_dir)
    store.set_paused(True, reason="Deploy restart")
    store.upsert_paused_run(
        run_id,
        {
            "kind": "issue",
            "issue_number": 110,
            "issue_title": "Hydrate stages test",
            "branch_name": "vibefab/issue-110",
            "is_rework": False,
            "stage": "publish",
            "detail": "Paused before publish stage",
        },
    )

    rt = FactoryRuntimeManager(config=cfg, github=github, audit=audit)
    try:
        active_runs = rt.get_runtime_state()["active_runs"]
        assert len(active_runs) == 1
        card = active_runs[0]
        assert card["run_id"] == run_id
        assert [s["stage"] for s in card["stages"]] == ["spec", "plan", "build", "test"]
        assert [s["decision"] for s in card["stages"]] == ["proceed", "proceed", "completed", "pass"]
    finally:
        rt.close()


def test_pause_controller_per_run_pause_parks_only_target_run() -> None:
    """Pausing a single run parks only that worker while sibling workers keep running."""
    controller = FactoryPauseController()
    parked_1 = threading.Event()
    resumed_1 = threading.Event()
    run2_steps: list[int] = []
    run2_done = threading.Event()

    controller.pause_run("run-1", reason="Focus resources on run-2")
    snap_before = controller.snapshot(active_run_ids=["run-1", "run-2"])
    assert snap_before["paused"] is False
    assert snap_before["state"] == "active"
    assert snap_before["run_pause_requested_ids"] == ["run-1"]
    assert snap_before["pausing_run_ids"] == ["run-1"]

    def _worker_1() -> None:
        def _on_ev(ev: dict[str, Any]) -> None:
            if ev["type"] == "run_paused":
                assert ev["individually_paused"] is True
                parked_1.set()

        controller.wait_if_paused(
            run_id="run-1",
            issue_number=1,
            stage="build",
            detail="Paused run-1 at build",
            on_event=_on_ev,
        )
        resumed_1.set()

    def _worker_2() -> None:
        for step in range(3):
            parked = controller.wait_if_paused(
                run_id="run-2",
                issue_number=2,
                stage="build",
                detail=f"Step {step}",
            )
            assert parked is False
            run2_steps.append(step)
        run2_done.set()

    t1 = threading.Thread(target=_worker_1, daemon=True)
    t2 = threading.Thread(target=_worker_2, daemon=True)
    t1.start()
    t2.start()

    assert parked_1.wait(timeout=3.0)
    assert run2_done.wait(timeout=3.0)
    assert run2_steps == [0, 1, 2]
    assert not resumed_1.is_set()

    snap_parked = controller.snapshot(active_run_ids=["run-1"])
    assert snap_parked["paused"] is False
    assert snap_parked["state"] == "active"
    assert snap_parked["paused_run_ids"] == ["run-1"]
    assert snap_parked["run_pause_requested_ids"] == ["run-1"]
    assert snap_parked["pausing_run_ids"] == []

    # Resuming run-1 wakes it cleanly
    assert controller.resume_run("run-1") is True
    assert resumed_1.wait(timeout=3.0)
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    snap_after = controller.snapshot(active_run_ids=[])
    assert snap_after["paused_run_ids"] == []
    assert snap_after["run_pause_requested_ids"] == []


def test_per_run_pause_retains_parallel_quota_and_blocks_replacement_dispatch(
    tmp_path: Path,
) -> None:
    """Pausing one task leaves sibling tasks running, but the paused task still holds its
    parallel quota slot so neither manual runs nor the daemon/HW scheduler can replace it."""
    state_dir = tmp_path / "state"
    cfg = FactoryConfig(
        target_repo="acme/demo",
        state_dir=state_dir,
        parallel=ParallelExecutionConfig(
            enabled=True,
            max_parallel_issues=2,
            max_local_llm_workers=2,
        ),
    )
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    for n in (1, 2, 3):
        github.create_issue(
            title=f"Task {n}",
            body="Body",
            labels=[StatusLabel.READY.value],
            number=n,
        )

    started_1 = threading.Event()
    started_2 = threading.Event()
    release_1 = threading.Event()
    allow_checkpoint_2 = threading.Event()
    finished: list[int] = []

    def _custom_runner(
        issue_number: int | None,
        force_rework: bool,
        profile: str,
        on_event: Any,
    ) -> RunSummary:
        assert issue_number is not None
        rid = get_current_execution_control().run_id or f"run-{issue_number}"
        on_event(
            {
                "type": "run_started",
                "run_id": rid,
                "issue_number": issue_number,
                "issue_title": f"Task {issue_number}",
                "branch_name": f"vibefab/issue-{issue_number}",
                "is_rework": force_rework,
                "profile": profile,
                "stage": "build",
            }
        )
        if issue_number == 1:
            started_1.set()
            assert release_1.wait(timeout=5.0)
            check_pause_or_cancel(run_id=rid, stage="build", detail="Task 1 checkpoint")
        elif issue_number == 2:
            started_2.set()
            assert allow_checkpoint_2.wait(timeout=5.0)
            check_pause_or_cancel(run_id=rid, stage="build", detail="Paused Task 2 at build")
        finished.append(issue_number)
        summary = RunSummary(
            run_id=rid,
            issue_number=issue_number,
            issue_title=f"Task {issue_number}",
            is_rework=force_rework,
            final_status=StatusLabel.DONE,
            branch_name=f"vibefab/issue-{issue_number}",
            usage=TokenUsage(),
        )
        on_event({"type": "run_finished", "run_id": rid, "summary": summary.model_dump()})
        return summary

    rt = FactoryRuntimeManager(
        config=cfg,
        github=github,
        custom_runner=_custom_runner,
    )
    app = create_app(rt)
    client = TestClient(app)
    try:
        r1 = client.post("/api/actions/run-issue", json={"issue_number": 1})
        r2 = client.post("/api/actions/run-issue", json={"issue_number": 2})
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert started_1.wait(timeout=3.0)
        assert started_2.wait(timeout=3.0)
        active_by_issue = {
            r["issue_number"]: r["run_id"] for r in rt.get_runtime_state()["active_runs"]
        }
        rid_1 = active_by_issue[1]
        rid_2 = active_by_issue[2]

        # Pause ONLY task #2 via HTTP API
        pause_resp = client.post(f"/api/runs/{rid_2}/pause", json={"reason": "Focus on #1"})
        assert pause_resp.status_code == 200
        body = pause_resp.json()
        assert body["paused"] is True
        assert body["run_id"] == rid_2
        assert body["pause"]["paused"] is False
        assert rid_2 in body["pause"]["run_pause_requested_ids"]
        assert rid_1 not in body["pause"]["run_pause_requested_ids"]

        # Let #2 reach its checkpoint and park cleanly
        allow_checkpoint_2.set()
        assert _wait_until(
            lambda: rid_2 in rt.get_pause_state()["paused_run_ids"],
            timeout=4.0,
        )
        assert rid_1 not in rt.get_pause_state()["paused_run_ids"]

        # Paused #2 MUST still count toward parallel quota (2/2) -> #3 cannot take its spot!
        r3 = client.post("/api/actions/run-issue", json={"issue_number": 3})
        assert r3.status_code == 409
        assert "at capacity (2/2 active runs)" in r3.json()["detail"]

        # Hardware scheduler must also see 2/2 active slots (0 available)
        with rt._lock:
            snaps = rt._active_worker_snapshots_unlocked()
        decision = rt._hw_controller.evaluate(snaps, sample_if_empty=False)
        assert decision.active_runs == 2
        assert decision.available_slots == 0
        assert decision.bottleneck == "max_parallel"

        # Meanwhile task #1 is NOT paused and finishes cleanly while #2 remains parked!
        release_1.set()
        assert _wait_until(lambda: 1 in finished, timeout=4.0)
        assert 2 not in finished
        assert rid_2 in rt.get_pause_state()["paused_run_ids"]

        # With #1 finished and #2 still paused, occupied slots = 1/2 (not 0/2!)
        with rt._lock:
            snaps_after = rt._active_worker_snapshots_unlocked()
            assert rt._occupied_parallel_slots_unlocked() == 1
        decision_after = rt._hw_controller.evaluate(snaps_after, sample_if_empty=False)
        assert decision_after.active_runs == 1
        assert decision_after.available_slots == 1

        # Global factory pause blocks individual run resume (409), then global resume keeps #2 parked!
        gp = client.post("/api/actions/pause", json={"reason": "Global pause"})
        assert gp.status_code == 200
        blocked_resume = client.post(f"/api/runs/{rid_2}/resume")
        assert blocked_resume.status_code == 409
        gr = client.post("/api/actions/resume")
        assert gr.status_code == 200
        assert rid_2 in rt.get_pause_state()["paused_run_ids"]
        assert 2 not in finished

        # Resuming #2 specifically wakes it and lets it complete
        resume_resp = client.post(f"/api/runs/{rid_2}/resume")
        assert resume_resp.status_code == 200
        assert resume_resp.json()["resumed"] is True
        assert _wait_until(lambda: 2 in finished, timeout=4.0)

        # Unknown run_id returns 404
        assert client.post("/api/runs/does-not-exist/pause").status_code == 404
        assert client.post("/api/runs/does-not-exist/resume").status_code == 404
    finally:
        rt.close()


def test_per_run_pause_survives_graceful_restart_and_retains_parallel_quota(
    tmp_path: Path,
) -> None:
    """An individually paused run stays paused after a graceful restart (while non-paused runs
    auto-resume) and continues to count toward `max_parallel_issues` so no new issue can steal
    its slot before it is explicitly resumed."""
    state_dir = tmp_path / "state"
    cfg = FactoryConfig(
        target_repo="acme/demo",
        state_dir=state_dir,
        parallel=ParallelExecutionConfig(
            enabled=True,
            max_parallel_issues=2,
            max_local_llm_workers=2,
        ),
    )
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    for n in (10, 20, 30):
        github.create_issue(
            title=f"Issue {n}",
            body="Body",
            labels=[StatusLabel.READY.value],
            number=n,
        )

    started_10 = threading.Event()
    started_20 = threading.Event()
    allow_cp_20 = threading.Event()

    def _runner_phase1(
        issue_number: int | None,
        force_rework: bool,
        profile: str,
        on_event: Any,
    ) -> RunSummary:
        assert issue_number is not None
        rid = get_current_execution_control().run_id or f"run-{issue_number}"
        on_event(
            {
                "type": "run_started",
                "run_id": rid,
                "issue_number": issue_number,
                "issue_title": f"Issue {issue_number}",
                "branch_name": f"vibefab/issue-{issue_number}",
                "is_rework": force_rework,
                "profile": profile,
                "stage": "build",
            }
        )
        if issue_number == 10:
            started_10.set()
            # Poll cooperative pause checkpoints until graceful shutdown drains us
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                check_pause_or_cancel(run_id=rid, stage="build", detail="Issue 10 build loop")
                time.sleep(0.02)
        elif issue_number == 20:
            started_20.set()
            assert allow_cp_20.wait(timeout=5.0)
            check_pause_or_cancel(run_id=rid, stage="build", detail="Issue 20 individually paused")
        return RunSummary(
            run_id=rid,
            issue_number=issue_number,
            issue_title=f"Issue {issue_number}",
            is_rework=force_rework,
            final_status=StatusLabel.DONE,
            branch_name=f"vibefab/issue-{issue_number}",
            usage=TokenUsage(),
        )

    rt1 = FactoryRuntimeManager(config=cfg, github=github, custom_runner=_runner_phase1)
    try:
        rt1.start_run_issue(10)
        rt1.start_run_issue(20)
        assert started_10.wait(timeout=3.0)
        assert started_20.wait(timeout=3.0)
        active_by_issue_1 = {
            r["issue_number"]: r["run_id"] for r in rt1.get_runtime_state()["active_runs"]
        }
        rid_10 = active_by_issue_1[10]
        rid_20 = active_by_issue_1[20]

        # Individually pause #20 while #10 keeps running
        rt1.pause_run(rid_20, reason="Defer #20")
        allow_cp_20.set()
        assert _wait_until(
            lambda: rid_20 in rt1.get_pause_state()["paused_run_ids"],
            timeout=4.0,
        )

        # Graceful shutdown drains #10 too and persists both runs
        drain = rt1.graceful_shutdown(reason="SIGTERM upgrade", timeout_seconds=5.0)
        assert drain["all_parked"] is True
        assert drain["auto_resume_on_start"] is True
    finally:
        rt1.close()

    # Verify disk state marks #20 as individually_paused and #10 as not individually_paused
    disk = PauseStore(state_dir).load()
    assert disk["paused"] is True
    assert disk["auto_resume_on_start"] is True
    assert disk["paused_runs"][rid_20]["individually_paused"] is True
    assert disk["paused_runs"][rid_10].get("individually_paused", False) is False

    # Restart runtime #2: #10 auto-resumes, #20 stays paused AND still counts toward quota (2/2)!
    phase2_started_10 = threading.Event()
    phase2_release_10 = threading.Event()
    phase2_completed: list[int] = []

    def _runner_phase2(
        issue_number: int | None,
        force_rework: bool,
        profile: str,
        on_event: Any,
    ) -> RunSummary:
        assert issue_number is not None
        rid = get_current_execution_control().run_id or f"run-{issue_number}"
        on_event(
            {
                "type": "run_started",
                "run_id": rid,
                "issue_number": issue_number,
                "issue_title": f"Issue {issue_number}",
                "branch_name": f"vibefab/issue-{issue_number}",
                "is_rework": force_rework,
                "profile": profile,
                "stage": "build",
            }
        )
        if issue_number == 10:
            phase2_started_10.set()
            assert phase2_release_10.wait(timeout=5.0)
        phase2_completed.append(issue_number)
        summary = RunSummary(
            run_id=rid,
            issue_number=issue_number,
            issue_title=f"Issue {issue_number}",
            is_rework=force_rework,
            final_status=StatusLabel.DONE,
            branch_name=f"vibefab/issue-{issue_number}",
            usage=TokenUsage(),
        )
        on_event({"type": "run_finished", "run_id": rid, "summary": summary.model_dump()})
        return summary

    rt2 = FactoryRuntimeManager(config=cfg, github=github, custom_runner=_runner_phase2)
    try:
        # #10 auto-resumed; #20 stayed individually paused!
        assert phase2_started_10.wait(timeout=4.0)
        rt_state = rt2.get_runtime_state()
        assert rt_state["pause"]["paused"] is False
        assert rid_20 in rt_state["pause"]["paused_run_ids"]
        assert rid_20 in rt_state["pause"]["run_pause_requested_ids"]
        assert 20 not in phase2_completed

        # Both slots (1 live + 1 suspended paused = 2/2) are occupied -> #30 MUST be rejected!
        with pytest.raises(RuntimeError, match="at capacity \\(2/2 active runs\\)"):
            rt2.start_run_issue(30)

        # Resume #20 explicitly -> relaunches from checkpoint and completes!
        res = rt2.resume_run(rid_20)
        assert res["resumed"] is True
        assert _wait_until(lambda: 20 in phase2_completed, timeout=4.0)

        # Release #10 so everything finishes cleanly
        phase2_release_10.set()
        assert _wait_until(lambda: 10 in phase2_completed, timeout=4.0)
    finally:
        rt2.close()



