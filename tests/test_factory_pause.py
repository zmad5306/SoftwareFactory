"""Tests for global factory pause/resume across in-progress runs, turns, verification, daemon, and UI API."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from pathlib import Path
from typing import Any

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
    RunCancelledError,
    check_pause_or_cancel,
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
from vibefab.roles.runner import _run_deterministic_checks
from vibefab.safety import CostBudgetTracker
from vibefab.ui.demo import create_demo_runtime
from vibefab.ui.runtime import FactoryRuntimeManager
from vibefab.ui.server import create_app
from vibefab.workspace.base import WorkspaceHandle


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
