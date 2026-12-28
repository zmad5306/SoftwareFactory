"""Tests for the SoftwareFactory web UI backend API, demo sandbox, and runtime controller."""

from __future__ import annotations

import time
from typing import Any

from conftest import ScriptedGateway, json_response
from fastapi.testclient import TestClient

from software_factory.config import FactoryConfig
from software_factory.github_client import InMemoryGitHubControlPlane
from software_factory.llm import LLMResponse, ToolCallRequest
from software_factory.models import RoleName
from software_factory.orchestrator import FactoryOrchestrator
from software_factory.ui.demo import create_demo_runtime
from software_factory.ui.server import create_app


def _wait_for_idle(client: TestClient, timeout_seconds: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        ov = client.get("/api/overview").json()
        if ov["runtime"]["worker_state"] == "idle":
            return ov
        time.sleep(0.05)
    raise AssertionError("Factory worker did not become idle in time")


def test_demo_overview_board_and_dag_structure() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        client = TestClient(create_app(runtime))

        # Bundled SPA should be served cleanly at root
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert "SoftwareFactory" in root_resp.text

        ov_resp = client.get("/api/overview")
        assert ov_resp.status_code == 200
        ov = ov_resp.json()
        assert ov["demo_mode"] is True
        assert ov["target_repo"] == "acme/payment-gateway"
        assert "local" in ov["available_profiles"]

        board_resp = client.get("/api/board")
        assert board_resp.status_code == 200
        board = board_resp.json()

        # Issue #3 (changes-requested) must preempt #4 (P0 ready) and #5 (P1 ready)
        assert board["queue_order"] == [3, 4, 5]
        assert board["counts"]["changes_requested"] == 1
        assert board["counts"]["ready_eligible"] == 2
        assert board["counts"]["waiting_on_dependencies"] == 3
        assert board["counts"]["blocked"] == 1
        assert board["counts"]["needs_human"] == 1
        assert board["counts"]["ready_for_uat"] == 1
        assert board["counts"]["done"] == 2

        # Verify DAG edge satisfaction flags (#1 -> #4 is satisfied, #10 -> #11 is unmet)
        edges = {(e["from"], e["to"]): e["satisfied"] for e in board["edges"]}
        assert edges[(1, 4)] is True
        assert edges[(10, 11)] is False
        assert edges[(3, 6)] is False
    finally:
        runtime.close()


def test_demo_issue_detail_and_audit_artifacts() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        client = TestClient(create_app(runtime))

        detail_resp = client.get("/api/issues/10")
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert detail["number"] == 10
        assert detail["existing_pr"] is not None
        assert len(detail["acceptance_criteria"]) == 4
        assert [d["number"] for d in detail["dependents"]] == [11]
        assert len(detail["runs"]) == 1

        assert client.get("/api/issues/9999").status_code == 404

        runs_resp = client.get("/api/runs")
        assert runs_resp.status_code == 200
        runs = runs_resp.json()["runs"]
        assert len(runs) == 3

        run_detail_resp = client.get("/api/runs/issue-10-demo-uat")
        assert run_detail_resp.status_code == 200
        run_detail = run_detail_resp.json()
        assert run_detail["has_diff"] is True
        assert len(run_detail["events"]) == 9

        first_event_id = run_detail["events"][0]["id"]
        ev_resp = client.get(f"/api/runs/issue-10-demo-uat/events/{first_event_id}")
        assert ev_resp.status_code == 200
        assert len(ev_resp.json()["transcript"]) >= 1

        diff_resp = client.get("/api/runs/issue-10-demo-uat/diff")
        assert diff_resp.status_code == 200
        assert "SlidingWindowLimiter" in diff_resp.text
    finally:
        runtime.close()


def test_demo_run_next_run_issue_and_merge_unblocks_dag() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        client = TestClient(create_app(runtime))

        # 1. Simulate merging PR for #10 -> #11 should immediately become ready_eligible!
        merge_resp = client.post("/api/demo/merge-pr/10")
        assert merge_resp.status_code == 200
        assert merge_resp.json()["affected_dependents"] == [11]

        board_after_merge = client.get("/api/board?refresh=true").json()
        assert 11 in board_after_merge["queue_order"]

        # 2. Run Next -> must pick #3 (changes-requested preempts everything)
        run_next_resp = client.post("/api/actions/run-next", json={"profile": "local"})
        assert run_next_resp.status_code == 200
        ov = _wait_for_idle(client)
        assert ov["runtime"]["last_run"]["issue_number"] == 3
        assert ov["runtime"]["last_run"]["final_status"] == "status:ready-for-uat"
        assert ov["runtime"]["last_run"]["rework_cycles"] == 1

        # 3. Run specific issue #4 -> completes and produces diff artifact
        run_issue_resp = client.post(
            "/api/actions/run-issue",
            json={"issue_number": 4, "force_rework": False, "profile": "local-split"},
        )
        assert run_issue_resp.status_code == 200
        ov2 = _wait_for_idle(client)
        run_id = ov2["runtime"]["last_run"]["run_id"]
        assert ov2["runtime"]["last_run"]["issue_number"] == 4
        assert client.get(f"/api/runs/{run_id}/diff").status_code == 200

        # Unknown profile returns 400
        bad_resp = client.post(
            "/api/actions/run-issue",
            json={"issue_number": 5, "profile": "nonexistent"},
        )
        assert bad_resp.status_code == 400
    finally:
        runtime.close()


def test_daemon_start_and_stop_controls() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        client = TestClient(create_app(runtime))
        start_resp = client.post(
            "/api/actions/daemon/start", json={"interval_seconds": 30, "profile": "local"}
        )
        assert start_resp.status_code == 200
        assert start_resp.json()["running"] is True

        stop_resp = client.post("/api/actions/daemon/stop")
        assert stop_resp.status_code == 200
        assert stop_resp.json()["running"] is False
    finally:
        runtime.close()


def test_real_orchestrator_emits_pipeline_events(factory_config: FactoryConfig) -> None:
    github = InMemoryGitHubControlPlane(repo="sandbox/calculator")
    github.create_issue(
        number=1,
        title="Add subtract function",
        body="## Acceptance Criteria\n- [ ] subtract(a, b) works\n",
        labels=["status:ready", "priority:P1"],
    )

    def handler(role: RoleName, _messages: list[dict[str, Any]], call_idx: int) -> LLMResponse:
        if role == RoleName.PRODUCT_OWNER:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Clear scope",
                    "acceptance_criteria": ["subtract(a, b) works"],
                }
            )
        if role == RoleName.ARCHITECT:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Add subtract",
                    "files_to_modify": ["calculator.py", "test_calculator.py"],
                    "test_plan": ["pytest -q"],
                }
            )
        if role == RoleName.DEVELOPER:
            if call_idx == 0:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="d1",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n\n\n"
                                    "def subtract(a: int, b: int) -> int:\n"
                                    "    return a - b\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response({"summary": "Added subtract", "files_changed": ["calculator.py"]})
        if role == RoleName.QA_TESTER:
            return json_response({"decision": "pass", "summary": "Tests pass"})
        if role == RoleName.CODE_REVIEWER:
            return json_response({"decision": "approve", "summary": "LGTM", "findings": []})
        if role == RoleName.INTERNAL_UAT:
            return json_response(
                {
                    "decision": "accept",
                    "summary": "Accepted",
                    "criteria_results": [{"criterion": "subtract(a, b) works", "passed": True}],
                }
            )
        return json_response({"decision": "approve"})

    captured: list[dict[str, Any]] = []
    orch = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=ScriptedGateway(handler),
        on_event=captured.append,
    )
    summary = orch.run_next()
    assert summary is not None
    event_types = [e["type"] for e in captured]
    assert event_types[0] == "workspace_prep"
    assert "run_started" in event_types
    assert "stage_started" in event_types
    assert "step_started" in event_types
    assert "step_completed" in event_types
    assert "tool_started" in event_types
    assert "tool_completed" in event_types
    assert "qa_command_started" in event_types
    assert "qa_command_completed" in event_types
    assert "review_routing" in event_types
    assert "stage_completed" in event_types
    assert event_types[-1] == "run_finished"


def test_runtime_tracks_live_step_progress() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        runtime.handle_pipeline_event(
            {
                "type": "workspace_prep",
                "run_id": "r-live-1",
                "issue_number": 10,
                "issue_title": "Test live progress",
                "branch_name": "factory/issue-10-test",
                "phase": "preparing_worktree",
                "message": "Preparing worktree...",
            }
        )
        state = runtime.get_runtime_state()
        assert state["active_run"] is not None
        assert state["active_run"]["current_stage"] == "workspace_prep"

        runtime.handle_pipeline_event(
            {
                "type": "stage_started",
                "run_id": "r-live-1",
                "stage": "developer",
                "rework_cycles": 0,
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "step_started",
                "run_id": "r-live-1",
                "role": "developer",
                "step": 3,
                "max_steps": 25,
                "model": "openai/local-qwen4",
                "is_final_turn": False,
            }
        )
        state2 = runtime.get_runtime_state()
        active = state2["active_run"]
        assert active is not None
        assert active["current_step"] == 3
        assert active["max_steps"] == 25
        assert active["current_phase"] == "llm_thinking"
        assert "step 3/25" in active["current_action"]

        runtime.handle_pipeline_event(
            {
                "type": "step_completed",
                "run_id": "r-live-1",
                "role": "developer",
                "step": 3,
                "max_steps": 25,
                "elapsed_seconds": 4.2,
                "tool_call_count": 1,
                "usage": {
                    "prompt_tokens": 1200,
                    "cached_tokens": 400,
                    "completion_tokens": 300,
                    "estimated_cost_usd": 0.001,
                },
                "total_usage": {
                    "prompt_tokens": 5200,
                    "cached_tokens": 1800,
                    "completion_tokens": 900,
                    "estimated_cost_usd": 0.004,
                },
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "tool_started",
                "run_id": "r-live-1",
                "role": "developer",
                "step": 3,
                "max_steps": 25,
                "tool": "write_file",
                "args_preview": "src/secret.rs",
                "index": 1,
                "total_in_step": 1,
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "tool_completed",
                "run_id": "r-live-1",
                "role": "developer",
                "step": 3,
                "max_steps": 25,
                "tool": "write_file",
                "args_preview": "src/secret.rs",
                "elapsed_seconds": 0.12,
                "ok": True,
                "output_preview": "Wrote 42 lines",
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "qa_command_started",
                "run_id": "r-live-1",
                "role": "qa_tester",
                "name": "test",
                "command": "cargo test",
                "index": 1,
                "total": 1,
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "qa_command_completed",
                "run_id": "r-live-1",
                "role": "qa_tester",
                "name": "test",
                "command": "cargo test",
                "index": 1,
                "total": 1,
                "exit_code": 0,
                "passed": True,
                "duration_seconds": 1.8,
            }
        )

        active_final = runtime.get_runtime_state()["active_run"]
        assert active_final is not None
        assert active_final["usage"]["prompt_tokens"] == 5200
        assert len(active_final["qa_commands"]) == 1
        assert active_final["qa_commands"][0]["status"] == "passed"
        assert len(active_final["activities"]) >= 4
    finally:
        runtime.close()
