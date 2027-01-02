"""Tests for multi-run UIRuntime state, per-run_id SSE routing, capacity gating, and cancellation."""

from __future__ import annotations

import threading
import time
from typing import Any

from fastapi.testclient import TestClient

from vibefab.config import ParallelExecutionConfig
from vibefab.models import RunSummary, StatusLabel
from vibefab.ui.demo import create_demo_runtime
from vibefab.ui.server import create_app


def test_ui_runtime_multi_run_state_per_run_events_and_scoped_finish() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        runtime.config.parallel = ParallelExecutionConfig(
            enabled=True,
            max_parallel_issues=3,
            max_local_llm_workers=2,
        )
        runtime._hw_controller.update_config(runtime.config.parallel)

        # Simulate two concurrent active runs emitting pipeline events
        runtime.handle_pipeline_event(
            {
                "type": "run_started",
                "run_id": "run-101",
                "issue_number": 4,
                "issue_title": "Add webhook retries",
                "branch_name": "factory/issue-4",
                "profile": "local",
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "run_started",
                "run_id": "run-102",
                "issue_number": 5,
                "issue_title": "Add idempotency key store",
                "branch_name": "factory/issue-5",
                "profile": "local",
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "stage_started",
                "run_id": "run-101",
                "stage": "build",
                "role": "dev",
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "stage_started",
                "run_id": "run-102",
                "stage": "review",
                "role": "review",
            }
        )

        state = runtime.get_runtime_state()
        assert state["worker_state"] == "running"
        assert state["max_parallel_issues"] == 3
        # Auto-scheduler status must only be active while the daemon is running
        assert state["scheduler_status"] is None
        active_by_id = {r["run_id"]: r for r in state["active_runs"]}
        assert set(active_by_id.keys()) == {"run-101", "run-102"}
        assert active_by_id["run-101"]["current_stage"] == "build"
        assert active_by_id["run-102"]["current_stage"] == "review"

        # Daemon-originated launches must be refused when the daemon is not running
        import pytest

        with pytest.raises(RuntimeError, match="Daemon is not running"):
            runtime._launch_single_run(issue_number=6, from_daemon=True)
        with pytest.raises(RuntimeError, match="Daemon is not running"):
            runtime.start_run_uat(10, from_daemon=True)

        # When daemon is running, scheduler_status is populated
        with runtime._lock:
            runtime._daemon_state["running"] = True
        try:
            running_state = runtime.get_runtime_state()
            assert running_state["scheduler_status"] is not None
        finally:
            with runtime._lock:
                runtime._daemon_state["running"] = False

        # Finishing run-101 must clear ONLY run-101 while keeping run-102 active!
        summary_101 = RunSummary(
            run_id="run-101",
            target_repo=runtime.config.target_repo,
            issue_number=4,
            issue_title="Add webhook retries",
            is_rework=False,
            final_status=StatusLabel.DONE.value,
            branch_name="factory/issue-4",
        )
        runtime.handle_pipeline_event(
            {
                "type": "run_finished",
                "run_id": "run-101",
                "summary": summary_101.model_dump(mode="json"),
            }
        )

        state_after = runtime.get_runtime_state()
        assert state_after["worker_state"] == "running"
        assert [r["run_id"] for r in state_after["active_runs"]] == ["run-102"]
        assert state_after["last_run"] is not None
        assert state_after["last_run"]["run_id"] == "run-101"

        # Finishing run-102 transitions worker_state back to idle
        summary_102 = RunSummary(
            run_id="run-102",
            target_repo=runtime.config.target_repo,
            issue_number=5,
            issue_title="Add idempotency key store",
            is_rework=False,
            final_status=StatusLabel.DONE.value,
            branch_name="factory/issue-5",
        )
        runtime.handle_pipeline_event(
            {
                "type": "run_finished",
                "run_id": "run-102",
                "summary": summary_102.model_dump(mode="json"),
            }
        )
        state_idle = runtime.get_runtime_state()
        assert state_idle["worker_state"] == "idle"
        assert state_idle["active_runs"] == []
    finally:
        runtime.close()


def test_ui_api_parallel_launches_capacity_409_and_cancel_endpoint() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    release = threading.Event()
    started_runs: list[str] = []
    started_cond = threading.Condition()

    try:
        runtime.config.parallel = ParallelExecutionConfig(
            enabled=True,
            max_parallel_issues=2,
            max_local_llm_workers=2,
        )
        runtime._hw_controller.update_config(runtime.config.parallel)

        class _BlockingOrchestrator:
            def __init__(self, on_event: Any) -> None:
                self._on_event = on_event

            def run_issue(
                self,
                issue_number: int,
                *,
                allow_unready: bool = False,
                run_id: str | None = None,
                cancel_event: threading.Event | None = None,
                **kwargs: Any,
            ) -> RunSummary:
                rid = run_id or f"run-{issue_number}"
                if self._on_event:
                    self._on_event(
                        {
                            "type": "run_started",
                            "run_id": rid,
                            "issue_number": issue_number,
                            "issue_title": f"Issue #{issue_number}",
                            "branch_name": f"factory/issue-{issue_number}",
                            "profile": "local",
                        }
                    )
                with started_cond:
                    started_runs.append(rid)
                    started_cond.notify_all()
                while not release.is_set():
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    time.sleep(0.02)
                was_cancelled = bool(cancel_event and cancel_event.is_set())
                summary = RunSummary(
                    run_id=rid,
                    target_repo=runtime.config.target_repo,
                    issue_number=issue_number,
                    issue_title=f"Issue #{issue_number}",
                    is_rework=False,
                    final_status=StatusLabel.READY.value if was_cancelled else StatusLabel.DONE.value,
                    branch_name=f"factory/issue-{issue_number}",
                )
                if self._on_event:
                    self._on_event(
                        {
                            "type": "run_finished",
                            "run_id": rid,
                            "summary": summary.model_dump(mode="json"),
                            "cancelled": was_cancelled,
                        }
                    )
                return summary

        runtime._custom_runner = None
        runtime._orchestrator_factory = lambda _cfg, cb: _BlockingOrchestrator(cb)  # type: ignore[assignment,return-value]
        client = TestClient(create_app(runtime))

        # Launch first issue (#4) -> 200
        r1 = client.post("/api/actions/run-issue", json={"issue_number": 4})
        assert r1.status_code == 200
        rid1 = r1.json()["run_id"]

        # Duplicate launch of already-running issue #4 -> 409
        r_dup = client.post("/api/actions/run-issue", json={"issue_number": 4})
        assert r_dup.status_code == 409

        # Launch second issue (#5) up to max_parallel_issues=2 -> 200
        r2 = client.post("/api/actions/run-issue", json={"issue_number": 5})
        assert r2.status_code == 200
        rid2 = r2.json()["run_id"]

        with started_cond:
            deadline = time.monotonic() + 3.0
            while len(started_runs) < 2 and time.monotonic() < deadline:
                started_cond.wait(timeout=0.1)
        assert len(started_runs) == 2

        # Third concurrent issue (#3) exceeds max_parallel_issues=2 -> 409
        r3 = client.post("/api/actions/run-issue", json={"issue_number": 3})
        assert r3.status_code == 409

        # Overview reports both active runs and max_parallel_issues=2
        ov = client.get("/api/overview").json()
        assert ov["runtime"]["max_parallel_issues"] == 2
        assert len(ov["runtime"]["active_runs"]) == 2

        # Cancel run 1 via POST /api/runs/{run_id}/cancel -> 200
        cancel_resp = client.post(f"/api/runs/{rid1}/cancel")
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["cancelled"] is True

        # Cancelling unknown run_id -> 404
        assert client.post("/api/runs/does-not-exist/cancel").status_code == 404

        # Wait for rid1 to finish while rid2 stays active
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            rt = client.get("/api/overview").json()["runtime"]
            if [r["run_id"] for r in rt["active_runs"]] == [rid2]:
                break
            time.sleep(0.03)
        assert [r["run_id"] for r in client.get("/api/overview").json()["runtime"]["active_runs"]] == [rid2]

        # Release second run and wait for idle
        release.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            rt = client.get("/api/overview").json()["runtime"]
            if rt["worker_state"] == "idle":
                break
            time.sleep(0.03)
        assert client.get("/api/overview").json()["runtime"]["worker_state"] == "idle"
    finally:
        release.set()
        runtime.close()


def test_parallel_daemon_rescope_reserves_issue_slot_and_prevents_duplicates() -> None:
    """start_run_rescope must bind issue_number into in-flight slots so overlapping daemon
    polls cannot launch duplicate concurrent rescopes for the same issue."""
    import pytest

    runtime = create_demo_runtime(step_delay_seconds=0.0)
    release = threading.Event()
    started_issues: list[int] = []
    started_ev = threading.Event()

    try:
        runtime.config.parallel = ParallelExecutionConfig(
            enabled=True,
            max_parallel_issues=3,
            max_local_llm_workers=2,
        )
        runtime._hw_controller.update_config(runtime.config.parallel)

        # Daemon-originated rescope is refused when daemon is not running
        with pytest.raises(RuntimeError, match="Daemon is not running"):
            runtime.start_run_rescope(30, from_daemon=True)

        def _fake_rescope_runner(
            issue_number: int,
            _provider: Any,
            _model: Any,
            _effort: Any,
            _skill: Any,
            _auto_apply: Any,
            on_event: Any,
        ) -> RunSummary:
            rid = f"rescope-{issue_number}"
            on_event(
                {
                    "type": "run_started",
                    "run_id": rid,
                    "issue_number": issue_number,
                    "issue_title": f"Story #{issue_number}",
                    "branch_name": f"vibefab/issue-{issue_number}",
                    "stage": "rescope",
                }
            )
            started_issues.append(issue_number)
            started_ev.set()
            release.wait(timeout=5.0)
            summary = RunSummary(
                run_id=rid,
                target_repo=runtime.config.target_repo,
                issue_number=issue_number,
                issue_title=f"Story #{issue_number}",
                is_rework=False,
                final_status=StatusLabel.TRACKING.value,
                branch_name=f"vibefab/issue-{issue_number}",
            )
            on_event(
                {
                    "type": "run_finished",
                    "run_id": rid,
                    "summary": summary.model_dump(mode="json"),
                }
            )
            return summary

        runtime._custom_rescope_runner = _fake_rescope_runner
        with runtime._lock:
            runtime._daemon_state["running"] = True

        resp = runtime.start_run_rescope(30, from_daemon=True)
        assert resp["started"] is True
        assert resp["mode"] == "rescope"
        assert resp["issue_number"] == 30

        # Immediately recorded in get_in_flight_issues() before worker even finishes starting
        assert 30 in runtime.get_in_flight_issues()

        # Duplicate rescope dispatch for the same issue must be rejected
        with pytest.raises(RuntimeError, match="already running issue #30"):
            runtime.start_run_rescope(30, from_daemon=True)

        assert started_ev.wait(timeout=3.0)
        assert started_issues == [30]

        release.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if 30 not in runtime.get_in_flight_issues():
                break
            time.sleep(0.02)
        assert 30 not in runtime.get_in_flight_issues()
    finally:
        release.set()
        with runtime._lock:
            runtime._daemon_state["running"] = False
        runtime.close()


def test_sse_enqueue_preserves_critical_events_under_backpressure() -> None:
    import asyncio

    from vibefab.ui.runtime import _enqueue_sse_event

    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=4)

    # Fill queue with low-priority logs + one critical run_finished event
    assert _enqueue_sse_event(q, {"type": "log", "seq": 1}) is False
    assert _enqueue_sse_event(q, {"type": "run_finished", "run_id": "run-124"}) is False
    assert _enqueue_sse_event(q, {"type": "log", "seq": 2}) is False
    assert _enqueue_sse_event(q, {"type": "system_stats", "seq": 3}) is False

    # Flood with many non-critical logs and telemetry updates -> critical event must survive
    for i in range(20):
        assert _enqueue_sse_event(q, {"type": "log", "seq": 100 + i}) is True

    # Incoming critical events must also land without evicting earlier critical events
    assert _enqueue_sse_event(q, {"type": "run_error", "run_id": "run-125"}) is True
    assert _enqueue_sse_event(q, {"type": "_shutdown"}) is True

    drained: list[dict[str, Any]] = []
    while not q.empty():
        drained.append(q.get_nowait())

    types = [ev["type"] for ev in drained]
    assert "run_finished" in types
    assert "run_error" in types
    assert "_shutdown" in types
    assert len(drained) == 4


def test_sse_broadcast_overflow_flag_and_active_run_ids_on_events() -> None:
    import asyncio

    runtime = create_demo_runtime(step_delay_seconds=0.0)
    runtime._stats_interval_seconds = 60.0

    async def _exercise() -> None:
        sub = runtime.subscribe()
        _, q = sub
        try:
            # Start two runs and verify authoritative active_run_ids on pipeline & worker_state events
            runtime.handle_pipeline_event(
                {
                    "type": "run_started",
                    "run_id": "run-a",
                    "issue_number": 124,
                    "issue_title": "Anchor LocalStorageBackend",
                    "branch_name": "vibefab/issue-124",
                    "profile": "local",
                }
            )
            runtime.handle_pipeline_event(
                {
                    "type": "run_started",
                    "run_id": "run-b",
                    "issue_number": 127,
                    "issue_title": "Restore green gate",
                    "branch_name": "vibefab/issue-127",
                    "profile": "local",
                }
            )
            runtime._broadcast_worker_state()
            await asyncio.sleep(0)

            emitted: list[dict[str, Any]] = []
            while not q.empty():
                emitted.append(q.get_nowait())
            worker_ev = next(ev for ev in emitted if ev.get("type") == "worker_state")
            assert worker_ev["active_run_ids"] == ["run-a", "run-b"]
            assert runtime.consume_subscriber_overflow(sub) is False

            # Finish run-a then flood >250 non-critical log events without draining
            summary_a = RunSummary(
                run_id="run-a",
                target_repo=runtime.config.target_repo,
                issue_number=124,
                issue_title="Anchor LocalStorageBackend",
                is_rework=False,
                final_status=StatusLabel.CHANGES_REQUESTED.value,
                branch_name="vibefab/issue-124",
            )
            runtime.handle_pipeline_event(
                {
                    "type": "run_finished",
                    "run_id": "run-a",
                    "summary": summary_a.model_dump(mode="json"),
                }
            )
            for i in range(280):
                runtime.broadcast({"type": "log", "message": f"burst-{i}"})
            await asyncio.sleep(0)

            # Subscriber must be flagged as overflowed, and run_finished must still be preserved
            assert runtime.consume_subscriber_overflow(sub) is True
            assert runtime.consume_subscriber_overflow(sub) is False

            buffered: list[dict[str, Any]] = []
            while not q.empty():
                buffered.append(q.get_nowait())
            finished_events = [ev for ev in buffered if ev.get("type") == "run_finished"]
            assert len(finished_events) == 1
            assert finished_events[0]["run_id"] == "run-a"
            assert finished_events[0]["active_run_ids"] == ["run-b"]
        finally:
            runtime.unsubscribe(sub)
            assert id(q) not in runtime._overflowed_subscribers

    try:
        asyncio.run(_exercise())
    finally:
        runtime.close()
