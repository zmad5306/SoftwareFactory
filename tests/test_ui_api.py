"""Tests for the SoftwareFactory web UI backend API, demo sandbox, and runtime controller."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response
from fastapi.testclient import TestClient

from vibefab.config import FactoryConfig
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.llm import LLMResponse, ToolCallRequest
from vibefab.models import RoleName
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.ui.demo import create_demo_runtime
from vibefab.ui.server import create_app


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
        assert "VibeFab" in root_resp.text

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
        assert board["counts"]["ready_for_merge"] == 1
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
        assert len(runs) == 6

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
        assert ov["runtime"]["last_run"]["final_status"] == "status:ready-for-merge"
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


def test_parse_github_remote_url() -> None:
    from vibefab.ui.repos import parse_github_remote_url

    assert parse_github_remote_url("https://github.com/zmad5306/SoftwareFactory.git") == (
        "zmad5306/SoftwareFactory"
    )
    assert parse_github_remote_url("https://github.com/acme/api-v2/") == "acme/api-v2"
    assert parse_github_remote_url("git@github.com:zmad5306/VeilAITest.git") == (
        "zmad5306/VeilAITest"
    )
    assert parse_github_remote_url("ssh://git@github.com/org-1/my.repo.git") == "org-1/my.repo"
    assert parse_github_remote_url("https://gitlab.com/acme/other.git") is None
    assert parse_github_remote_url("not-a-url") is None


def test_scan_local_repos_discovers_depth_1_and_2(tmp_path: Any) -> None:
    import subprocess

    from vibefab.ui.repos import scan_local_repos

    root = tmp_path / "repos"
    root.mkdir()

    # Depth 1 repo with .factory.yml and AGENTS.md
    r1 = root / "alpha"
    r1.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=r1, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/alpha.git"],
        cwd=r1,
        check=True,
        capture_output=True,
    )
    (r1 / ".factory.yml").write_text("version: 1\n", encoding="utf-8")
    (r1 / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")

    # Depth 2 repo (org/repo layout)
    r2 = root / "org" / "beta"
    r2.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "develop"], cwd=r2, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/org/beta.git"],
        cwd=r2,
        check=True,
        capture_output=True,
    )

    # Non-GitHub repo should be ignored
    r3 = root / "gitlab-only"
    r3.mkdir()
    subprocess.run(["git", "init"], cwd=r3, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://gitlab.com/org/gamma.git"],
        cwd=r3,
        check=True,
        capture_output=True,
    )

    found = scan_local_repos(root)
    by_name = {item["full_name"]: item for item in found}
    assert set(by_name.keys()) == {"acme/alpha", "org/beta"}
    assert by_name["acme/alpha"]["has_factory_yml"] is True
    assert by_name["acme/alpha"]["has_agents_md"] is True
    assert by_name["acme/alpha"]["default_branch"] == "main"
    assert by_name["org/beta"]["has_factory_yml"] is False
    assert by_name["org/beta"]["default_branch"] == "develop"


def test_audit_store_migrates_legacy_db_and_filters_by_repo(tmp_path: Any) -> None:
    import sqlite3

    from vibefab.audit import AuditStore
    from vibefab.models import RunSummary

    db_path = tmp_path / "audit.db"
    # Create a legacy runs table WITHOUT target_repo column
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            issue_number INTEGER NOT NULL,
            issue_title TEXT NOT NULL,
            branch_name TEXT NOT NULL,
            is_rework INTEGER NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            final_status TEXT,
            pr_number INTEGER,
            pr_url TEXT,
            rework_cycles INTEGER NOT NULL DEFAULT 0,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            cached_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
            reason TEXT NOT NULL DEFAULT '',
            diff_text TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.commit()
    conn.close()

    store = AuditStore(db_path, tmp_path / "artifacts")
    store.start_run(
        run_id="r-a",
        issue_number=1,
        issue_title="Repo A issue",
        branch_name="factory/issue-1",
        is_rework=False,
        target_repo="acme/repo-a",
    )
    store.finish_run(
        RunSummary(
            run_id="r-a",
            target_repo="acme/repo-a",
            issue_number=1,
            issue_title="Repo A issue",
            branch_name="factory/issue-1",
            is_rework=False,
            final_status="status:ready-for-uat",
        )
    )
    store.start_run(
        run_id="r-b",
        issue_number=2,
        issue_title="Repo B issue",
        branch_name="factory/issue-2",
        is_rework=False,
        target_repo="acme/repo-b",
    )
    store.finish_run(
        RunSummary(
            run_id="r-b",
            target_repo="acme/repo-b",
            issue_number=2,
            issue_title="Repo B issue",
            branch_name="factory/issue-2",
            is_rework=False,
            final_status="status:blocked",
        )
    )

    assert [r.run_id for r in store.list_runs(target_repo="acme/repo-a")] == ["r-a"]
    assert [r.run_id for r in store.list_runs(target_repo="acme/repo-b")] == ["r-b"]
    assert {r.run_id for r in store.list_runs()} == {"r-a", "r-b"}


def test_repos_api_switching_persistence_and_run_scope(
    tmp_path: Any,
    factory_config: FactoryConfig,
) -> None:
    import subprocess

    from vibefab.models import RunSummary
    from vibefab.ui.runtime import FactoryRuntimeManager

    # Create a real local repos root with one checkout
    repos_root = tmp_path / "my-repos"
    checkout = repos_root / "service-x"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=checkout, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/acme/service-x.git"],
        cwd=checkout,
        check=True,
        capture_output=True,
    )

    cfg = factory_config.model_copy(deep=True)
    cfg.target_repo = "acme/initial-repo"
    cfg.default_branch = "main"
    cfg.state_dir = tmp_path / "state"

    gh = InMemoryGitHubControlPlane(repo="acme/initial-repo")
    runtime = FactoryRuntimeManager(config=cfg, github=gh, demo_mode=False)
    try:
        # Seed audit runs for two repos
        runtime.audit.start_run(
            run_id="run-init",
            issue_number=1,
            issue_title="Init run",
            branch_name="factory/issue-1",
            is_rework=False,
            target_repo="acme/initial-repo",
        )
        runtime.audit.finish_run(
            RunSummary(
                run_id="run-init",
                target_repo="acme/initial-repo",
                issue_number=1,
                issue_title="Init run",
                branch_name="factory/issue-1",
                is_rework=False,
                final_status="status:ready-for-uat",
            )
        )
        runtime.audit.start_run(
            run_id="run-svc",
            issue_number=7,
            issue_title="Service X run",
            branch_name="factory/issue-7",
            is_rework=False,
            target_repo="acme/service-x",
        )
        runtime.audit.finish_run(
            RunSummary(
                run_id="run-svc",
                target_repo="acme/service-x",
                issue_number=7,
                issue_title="Service X run",
                branch_name="factory/issue-7",
                is_rework=False,
                final_status="status:ready-for-uat",
            )
        )

        client = TestClient(create_app(runtime))

        # 1. Invalid repos_dir returns 400
        bad_dir = client.post(
            "/api/repos/settings", json={"repos_dir": str(tmp_path / "does-not-exist")}
        )
        assert bad_dir.status_code == 400

        # 2. Valid repos_dir discovers acme/service-x
        ok_dir = client.post("/api/repos/settings", json={"repos_dir": str(repos_root)})
        assert ok_dir.status_code == 200
        names = {r["full_name"] for r in ok_dir.json()["repos"]}
        assert {"acme/initial-repo", "acme/service-x"}.issubset(names)

        # 3. Run history defaults to active repo, scope=all returns both
        assert [r["run_id"] for r in client.get("/api/runs?scope=repo").json()["runs"]] == [
            "run-init"
        ]
        assert len(client.get("/api/runs?scope=all").json()["runs"]) == 2

        # 4. Switch to discovered local repo -> updates active repo and run scope
        sel = client.post("/api/repos/select", json={"full_name": "acme/service-x"})
        assert sel.status_code == 200
        assert sel.json()["active_repo"] == "acme/service-x"
        assert [r["run_id"] for r in client.get("/api/runs?scope=repo").json()["runs"]] == [
            "run-svc"
        ]

        # 5. Add a custom repo without activating, then delete it
        added = client.post(
            "/api/repos/custom",
            json={"full_name": "acme/custom-one", "default_branch": "main", "activate": False},
        )
        assert added.status_code == 200
        assert any(r["full_name"] == "acme/custom-one" for r in added.json()["repos"])

        deleted = client.delete("/api/repos/custom/acme/custom-one")
        assert deleted.status_code == 200
        assert not any(r["full_name"] == "acme/custom-one" for r in deleted.json()["repos"])

        # 6. Switching while worker is busy returns 409
        runtime._worker_running = True
        try:
            busy_resp = client.post(
                "/api/repos/select", json={"full_name": "acme/initial-repo"}
            )
            assert busy_resp.status_code == 409
        finally:
            runtime._worker_running = False
    finally:
        runtime.close()

    # 7. Verify ui_settings.json persists active_repo and repos_dir across restarts
    cfg2 = factory_config.model_copy(deep=True)
    cfg2.target_repo = "acme/initial-repo"
    cfg2.default_branch = "main"
    cfg2.state_dir = tmp_path / "state"
    runtime2 = FactoryRuntimeManager(config=cfg2, github=None, demo_mode=False)
    try:
        assert runtime2.config.target_repo == "acme/service-x"
        assert runtime2.config.repo_clone_url is None
        assert runtime2._repos_dir == repos_root.resolve()
    finally:
        runtime2.close()


def test_runtime_tracks_developer_local_verification_and_clears_stale_qa_pills() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        runtime.handle_pipeline_event(
            {
                "type": "run_started",
                "run_id": "r-dev-verify-1",
                "issue_number": 10,
                "issue_title": "Test developer checks",
            }
        )
        runtime.handle_pipeline_event(
            {"type": "stage_started", "run_id": "r-dev-verify-1", "stage": "developer"}
        )
        runtime.handle_pipeline_event(
            {
                "type": "dev_command_started",
                "run_id": "r-dev-verify-1",
                "name": "test",
                "command": "pytest -q",
                "index": 1,
                "total": 1,
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "dev_command_completed",
                "run_id": "r-dev-verify-1",
                "name": "test",
                "command": "pytest -q",
                "index": 1,
                "total": 1,
                "exit_code": 1,
                "passed": False,
                "duration_seconds": 0.4,
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "dev_verification_failed",
                "run_id": "r-dev-verify-1",
                "attempt": 1,
                "max_attempts": 3,
                "failures": ["Command `test` (`pytest -q`) exited with code 1"],
            }
        )

        active = runtime.get_runtime_state()["active_run"]
        assert active is not None
        assert active["current_phase"] == "dev_fixing"
        assert len(active["dev_commands"]) == 1
        assert active["dev_commands"][0]["status"] == "failed"

        # Simulate a stale QA pill and verify starting developer clears both pill lists.
        runtime.handle_pipeline_event(
            {
                "type": "qa_command_completed",
                "run_id": "r-dev-verify-1",
                "name": "lint",
                "command": "cargo clippy",
                "exit_code": 1,
                "passed": False,
                "duration_seconds": 0.1,
            }
        )
        assert len(runtime.get_runtime_state()["active_run"]["qa_commands"]) == 1

        runtime.handle_pipeline_event(
            {
                "type": "stage_started",
                "run_id": "r-dev-verify-1",
                "stage": "developer",
                "rework_cycles": 1,
            }
        )
        active2 = runtime.get_runtime_state()["active_run"]
        assert active2["dev_commands"] == []
        assert active2["qa_commands"] == []
    finally:
        runtime.close()


def test_profile_select_api_and_persistence(
    tmp_path: Any,
    factory_config: FactoryConfig,
) -> None:
    from vibefab.config import ModelProfile, RoleModelConfig
    from vibefab.ui.runtime import FactoryRuntimeManager

    cfg = factory_config.model_copy(deep=True)
    cfg.state_dir = tmp_path / "state"
    cfg.profiles["fast-local"] = ModelProfile(default=RoleModelConfig(model="openai/qwen-fast"))
    cfg.profiles["big-local"] = ModelProfile(default=RoleModelConfig(model="openai/qwen-big"))
    cfg.active_profile = "fast-local"

    gh = InMemoryGitHubControlPlane(repo=cfg.target_repo)
    runtime = FactoryRuntimeManager(config=cfg, github=gh, demo_mode=False)
    try:
        client = TestClient(create_app(runtime))

        ov0 = client.get("/api/overview").json()
        assert ov0["active_profile"] == "fast-local"
        assert ov0["roles"]["build"]["model"] == "openai/qwen-fast"
        assert ov0["profiles"]["fast-local"]["build_model"] == "openai/qwen-fast"
        assert ov0["profiles"]["big-local"]["build_model"] == "openai/qwen-big"
        assert "openai/qwen-big" in ov0["profiles"]["big-local"]["models"]

        # Unknown profile returns 400
        assert client.post("/api/profile/select", json={"profile": "nope"}).status_code == 400

        # Valid switch updates overview roles & daemon state
        res = client.post("/api/profile/select", json={"profile": "big-local"})
        assert res.status_code == 200
        body = res.json()
        assert body["active_profile"] == "big-local"
        assert body["roles"]["build"]["model"] == "openai/qwen-big"
        assert body["runtime"]["daemon"]["profile"] == "big-local"

        # Switching while worker is busy returns 409
        runtime._worker_running = True
        try:
            assert (
                client.post("/api/profile/select", json={"profile": "fast-local"}).status_code
                == 409
            )
        finally:
            runtime._worker_running = False
    finally:
        runtime.close()

    # Persisted active_profile is restored across restarts via ui_settings.json
    cfg2 = factory_config.model_copy(deep=True)
    cfg2.state_dir = tmp_path / "state"
    cfg2.profiles["fast-local"] = ModelProfile(default=RoleModelConfig(model="openai/qwen-fast"))
    cfg2.profiles["big-local"] = ModelProfile(default=RoleModelConfig(model="openai/qwen-big"))
    cfg2.active_profile = "fast-local"
    runtime2 = FactoryRuntimeManager(config=cfg2, github=gh, demo_mode=False)
    try:
        assert runtime2.config.active_profile == "big-local"
    finally:
        runtime2.close()


def test_ui_verification_endpoints_and_path_traversal_rejection(
    factory_config: FactoryConfig,
    tmp_path: Any,
) -> None:
    from pathlib import Path

    from vibefab.models import RunSummary, StatusLabel
    from vibefab.ui.runtime import FactoryRuntimeManager

    tiny_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc`\x00\x00"
        b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    cfg = factory_config.model_copy(deep=True)
    cfg.state_dir = Path(tmp_path) / "state"
    cfg.sandbox.backend = "docker"
    cfg.sandbox.xvfb = True
    gh = InMemoryGitHubControlPlane(repo=cfg.target_repo)
    gh.create_issue(number=7, title="Desktop UI polish", labels=["status:ready"])

    runtime = FactoryRuntimeManager(config=cfg, github=gh, demo_mode=False)
    try:
        run_id = "issue-7-ui-test"
        runtime.audit.start_run(
            run_id=run_id,
            issue_number=7,
            issue_title="Desktop UI polish",
            is_rework=False,
            branch_name="factory/issue-7",
            target_repo=cfg.target_repo,
            sandbox_backend="docker",
        )
        runtime.audit.finish_run(
            RunSummary(
                run_id=run_id,
                target_repo=cfg.target_repo,
                issue_number=7,
                issue_title="Desktop UI polish",
                is_rework=False,
                final_status=StatusLabel.READY_FOR_MERGE,
                branch_name="factory/issue-7",
                sandbox_backend="docker",
            )
        )
        src_shot = Path(tmp_path) / "shot.png"
        src_shot.write_bytes(tiny_png)
        # Also place a decoy secret file outside ui_verification/ to verify traversal cannot read it
        secret_file = runtime.audit.artifacts_dir / "secret.png"
        secret_file.write_bytes(b"SECRET_DO_NOT_LEAK")

        runtime.audit.save_ui_verification_artifact(
            run_id=run_id,
            report={
                "enabled": True,
                "executed": True,
                "mode": "desktop",
                "backend": "docker",
                "passed": True,
                "summary": "Desktop UI passed",
                "routes_checked": [],
                "console_errors": [],
                "page_errors": [],
                "failures": [],
                "screenshots": [
                    {
                        "filename": "veil-desktop-xvfb.png",
                        "label": "veil desktop xvfb",
                        "viewport": "desktop",
                        "relative_path": "ui_verification/veil-desktop-xvfb.png",
                    }
                ],
                "duration_seconds": 1.2,
            },
            screenshots=[(src_shot, "veil-desktop-xvfb.png")],
        )

        client = TestClient(create_app(runtime))

        # Overview includes sandbox summary
        ov = client.get("/api/overview").json()
        assert ov["sandbox"]["backend"] == "docker"
        assert ov["sandbox"]["xvfb"] is True

        # Run list and run detail expose sandbox_backend & ui_verification
        runs_payload = client.get("/api/runs").json()
        assert runs_payload["runs"][0]["sandbox_backend"] == "docker"
        assert runs_payload["runs"][0]["has_ui_verification"] is True

        detail = client.get(f"/api/runs/{run_id}").json()
        assert detail["has_ui_verification"] is True
        assert detail["ui_verification"]["passed"] is True
        shot_url = detail["ui_verification"]["screenshots"][0]["url"]
        assert shot_url == f"/api/runs/{run_id}/ui-verification/screenshots/veil-desktop-xvfb.png"

        # Issue detail exposes latest_ui_verification
        issue_detail = client.get("/api/issues/7").json()
        assert issue_detail["latest_ui_verification"]["passed"] is True
        assert issue_detail["runs"][0]["sandbox_backend"] == "docker"

        # Direct UI verification report endpoint
        rep_resp = client.get(f"/api/runs/{run_id}/ui-verification")
        assert rep_resp.status_code == 200
        assert rep_resp.json()["mode"] == "desktop"
        assert client.get("/api/runs/missing-run/ui-verification").status_code == 404

        # Valid PNG screenshot endpoint
        shot_resp = client.get(shot_url)
        assert shot_resp.status_code == 200
        assert shot_resp.headers["content-type"] == "image/png"
        assert shot_resp.content == tiny_png

        # Strict path-traversal and non-PNG rejections
        for bad_path in (
            f"/api/runs/{run_id}/ui-verification/screenshots/..%2F..%2Fsecret.png",
            f"/api/runs/{run_id}/ui-verification/screenshots/subdir/veil-desktop-xvfb.png",
            f"/api/runs/{run_id}/ui-verification/screenshots/ui_verification.json",
            f"/api/runs/{run_id}/ui-verification/screenshots/..%5Csecret.png",
        ):
            bad_resp = client.get(bad_path)
            assert bad_resp.status_code in {400, 404}, f"Unexpected {bad_resp.status_code} for {bad_path}"
            assert b"SECRET_DO_NOT_LEAK" not in bad_resp.content

        # Missing screenshot returns 404
        assert (
            client.get(f"/api/runs/{run_id}/ui-verification/screenshots/does-not-exist.png").status_code
            == 404
        )
    finally:
        runtime.close()


def test_issue_lifecycle_multi_run_loopbacks_refinement_and_live_overlay(
    tmp_path: Any,
) -> None:
    from vibefab.audit import AuditStore
    from vibefab.models import RunSummary, StatusLabel, ThroughputStats, TokenUsage
    from vibefab.refinement.models import CreatedIssueRef, PublishResult, RefinementSession
    from vibefab.ui.runtime import FactoryRuntimeManager

    config = FactoryConfig(
        target_repo="acme/lifecycle-app",
        default_branch="main",
        state_dir=tmp_path / ".state",
    )
    github = InMemoryGitHubControlPlane(repo="acme/lifecycle-app")
    github.create_issue(
        number=12,
        title="Original epic monolith auth ticket",
        state="closed",
        body="Split into smaller issues.",
    )
    github.create_issue(
        number=42,
        title="Harden OAuth token verification",
        labels=["status:in-progress", "priority:P1"],
        body=(
            "<!-- vibefab-meta\n"
            "split_from: #12\n"
            "-->\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Reject invalid signatures\n"
        ),
    )
    pr = github.open_or_update_pr(
        head_branch="vibefab/issue-42-oauth-verification",
        base_branch="main",
        title="[Factory #42] Harden OAuth token verification",
        body="Closes #42",
    )

    audit = AuditStore(db_path=config.audit_db_path, artifacts_dir=config.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=config, github=github, audit=audit)
    try:
        # 1. Seed a Refinement Studio session that split #12 into #42
        runtime.refinement_store.save_session(
            RefinementSession(
                id="refine-sess-42",
                repo_full_name="acme/lifecycle-app",
                title="Split OAuth hardening stories",
                mode="existing_issue",
                source_issue_number=12,
                stage="published",
                provider="antigravity",
                model="gemini-4-neon",
                publish_result=PublishResult(
                    dry_run=False,
                    superseded_source_issue=12,
                    story_issues=[
                        CreatedIssueRef(
                            key="S1",
                            number=42,
                            title="Harden OAuth token verification",
                            html_url="https://github.com/acme/lifecycle-app/issues/42",
                        )
                    ],
                ),
                created_at="2026-12-30T10:00:00+00:00",
                updated_at="2026-12-30T10:05:00+00:00",
            )
        )

        # 2. Run #1: Initial run with internal Security Review reject -> Fallback Unblock -> Merge request_changes
        audit.start_run(
            run_id="run-42-1",
            issue_number=42,
            issue_title="Harden OAuth token verification",
            is_rework=False,
            branch_name=pr.head_branch,
            target_repo="acme/lifecycle-app",
        )
        audit.record_role_event(
            run_id="run-42-1",
            role=RoleName.SPEC,
            model="openai/qwen3-coder-30b",
            iteration=1,
            decision="proceed",
            usage=TokenUsage(prompt_tokens=1000, cached_tokens=200, completion_tokens=200, estimated_cost_usd=0.001),
            transcript=[{"role": "assistant", "content": "LONG_TRANSCRIPT_SHOULD_NOT_LEAK"}],
            structured_output={"decision": "proceed", "summary": "Scope validated cleanly."},
        )
        audit.record_role_event(
            run_id="run-42-1",
            role=RoleName.PLAN,
            model="openai/qwen3-coder-30b",
            iteration=2,
            decision="proceed",
            usage=TokenUsage(prompt_tokens=1500, cached_tokens=500, completion_tokens=300, estimated_cost_usd=0.0015),
            transcript=[],
            structured_output={"decision": "proceed", "plan_summary": "Update oauth verifier module."},
        )
        audit.record_role_event(
            run_id="run-42-1",
            role=RoleName.BUILD,
            model="openai/qwen3-coder-30b",
            iteration=3,
            decision="completed",
            usage=TokenUsage(prompt_tokens=3000, cached_tokens=1000, completion_tokens=700, estimated_cost_usd=0.003),
            transcript=[],
            structured_output={"summary": "Implemented verifier pass 1."},
        )
        audit.record_role_event(
            run_id="run-42-1",
            role=RoleName.SECURITY_REVIEW,
            model="openai/qwen3-coder-30b",
            iteration=4,
            decision="reject",
            usage=TokenUsage(prompt_tokens=1400, cached_tokens=400, completion_tokens=250, estimated_cost_usd=0.0012),
            transcript=[],
            structured_output={
                "decision": "reject",
                "summary": "Missing audience validation on OAuth token.",
                "findings": [{"severity": "critical", "file": "src/oauth.py", "message": "Verify aud claim"}],
            },
        )
        audit.record_role_event(
            run_id="run-42-1",
            role=RoleName.FALLBACK_UNBLOCK,
            model="antigravity/gemini-4-neon (high)",
            iteration=5,
            decision="completed",
            usage=TokenUsage(prompt_tokens=2500, cached_tokens=500, completion_tokens=500, estimated_cost_usd=0.012),
            transcript=[],
            structured_output={"summary": "[Fallback Unblock] Added strict aud and iss claim checks."},
        )
        audit.record_role_event(
            run_id="run-42-1",
            role=RoleName.ACCEPT,
            model="openai/qwen3-coder-30b",
            iteration=6,
            decision="accept",
            usage=TokenUsage(prompt_tokens=1200, cached_tokens=400, completion_tokens=200, estimated_cost_usd=0.001),
            transcript=[],
            structured_output={"decision": "accept", "summary": "All criteria verified."},
        )
        audit.record_role_event(
            run_id="run-42-1",
            role=RoleName.MERGE,
            model="antigravity/gemini-4-neon (high)",
            iteration=7,
            decision="request_changes",
            usage=TokenUsage(prompt_tokens=3200, cached_tokens=800, completion_tokens=400, estimated_cost_usd=0.015),
            transcript=[],
            structured_output={
                "verdict": {
                    "decision": "request_changes",
                    "summary": "Missing clock skew tolerance unit test.",
                    "findings": [
                        {"severity": "critical", "message": "Clock skew check missing"},
                        {"severity": "major", "message": "Add expired token test"},
                    ],
                }
            },
        )
        audit.finish_run(
            RunSummary(
                run_id="run-42-1",
                target_repo="acme/lifecycle-app",
                issue_number=42,
                issue_title="Harden OAuth token verification",
                is_rework=False,
                final_status=StatusLabel.CHANGES_REQUESTED,
                branch_name=pr.head_branch,
                pr_number=pr.number,
                pr_url=pr.html_url,
                rework_cycles=1,
                usage=TokenUsage(prompt_tokens=13800, cached_tokens=3800, completion_tokens=2550, estimated_cost_usd=0.0347),
                throughput=ThroughputStats(
                    avg_tokens_per_second=55.0,
                    max_tokens_per_second=72.0,
                    generation_seconds=46.4,
                    timed_completion_tokens=2550,
                    samples=6,
                ),
                reason="External UAT requested changes (round 1/3, antigravity/gemini-4-neon (high)): Missing clock skew tolerance unit test.",
                started_at="2026-12-30T10:10:00+00:00",
                finished_at="2026-12-30T10:20:00+00:00",
            )
        )

        # 3. Run #2: Rework run that hits token cap -> escalated to needs-human
        audit.start_run(
            run_id="run-42-2",
            issue_number=42,
            issue_title="Harden OAuth token verification",
            is_rework=True,
            branch_name=pr.head_branch,
            target_repo="acme/lifecycle-app",
        )
        audit.record_role_event(
            run_id="run-42-2",
            role=RoleName.PLAN,
            model="openai/qwen3-coder-30b",
            iteration=1,
            decision="proceed",
            usage=TokenUsage(prompt_tokens=1800, cached_tokens=600, completion_tokens=300, estimated_cost_usd=0.0014),
            transcript=[],
            structured_output={"decision": "proceed", "plan_summary": "Add clock skew tolerance."},
        )
        audit.finish_run(
            RunSummary(
                run_id="run-42-2",
                target_repo="acme/lifecycle-app",
                issue_number=42,
                issue_title="Harden OAuth token verification",
                is_rework=True,
                final_status=StatusLabel.NEEDS_HUMAN,
                branch_name=pr.head_branch,
                pr_number=pr.number,
                pr_url=pr.html_url,
                rework_cycles=0,
                usage=TokenUsage(prompt_tokens=1800, cached_tokens=600, completion_tokens=300, estimated_cost_usd=0.0014),
                reason="Token budget exceeded during build retry.",
                started_at="2026-12-30T10:25:00+00:00",
                finished_at="2026-12-30T10:29:00+00:00",
            )
        )

        # 4. Run #3: Live active run overlaid in runtime!
        runtime.handle_pipeline_event(
            {
                "type": "run_started",
                "run_id": "run-42-3-live",
                "issue_number": 42,
                "issue_title": "Harden OAuth token verification",
                "branch_name": pr.head_branch,
                "is_rework": True,
                "timestamp": "2026-12-30T10:35:00+00:00",
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "stage_completed",
                "run_id": "run-42-3-live",
                "issue_number": 42,
                "role": "plan",
                "stage": "plan",
                "model": "openai/qwen3-coder-30b",
                "iteration": 1,
                "decision": "proceed",
                "usage": {"prompt_tokens": 900, "cached_tokens": 300, "completion_tokens": 150, "estimated_cost_usd": 0.0008},
                "total_usage": {"prompt_tokens": 900, "cached_tokens": 300, "completion_tokens": 150, "estimated_cost_usd": 0.0008},
                "summary": "Planned minimal skew tolerance fix.",
                "timestamp": "2026-12-30T10:36:00+00:00",
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "stage_started",
                "run_id": "run-42-3-live",
                "issue_number": 42,
                "stage": "build",
                "timestamp": "2026-12-30T10:36:30+00:00",
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "step_started",
                "run_id": "run-42-3-live",
                "issue_number": 42,
                "role": "build",
                "model": "openai/qwen3-coder-30b",
                "step": 2,
                "max_steps": 12,
                "timestamp": "2026-12-30T10:36:35+00:00",
            }
        )

        client = TestClient(create_app(runtime))
        resp = client.get("/api/issues/42/lifecycle")
        assert resp.status_code == 200
        data = resp.json()

        # Header metadata & aggregates
        assert data["issue_number"] == 42
        assert data["issue_title"] == "Harden OAuth token verification"
        assert data["pr_number"] == pr.number
        assert data["pr_state"] == "open"
        assert data["total_runs"] == 3
        assert data["total_rework_cycles"] == 1
        assert data["has_live_run"] is True
        assert data["provenance"]["used_fallback_unblock"] is True
        assert data["provenance"]["used_frontier_merge"] is True
        assert data["usage"]["prompt_tokens"] == 13800 + 1800 + 900

        # Refinement & rescope lineage
        assert len(data["refinement_events"]) == 1
        assert data["refinement_events"][0]["session_id"] == "refine-sess-42"
        assert data["rescope_lineage"]["split_from"] == 12
        assert data["rescope_lineage"]["split_from_title"] == "Original epic monolith auth ticket"

        # Chronological runs + loopback classification
        runs = data["runs"]
        assert [r["run_id"] for r in runs] == ["run-42-1", "run-42-2", "run-42-3-live"]
        assert [r["run_index"] for r in runs] == [1, 2, 3]

        r1_steps = runs[0]["steps"]
        assert len(r1_steps) == 7
        # Full transcripts must NOT be returned in lifecycle steps
        assert "LONG_TRANSCRIPT_SHOULD_NOT_LEAK" not in resp.text
        sec_step = next(s for s in r1_steps if s["stage"] == "security_review")
        assert sec_step["triggered_loopback"] is True
        assert sec_step["loopback_target"] == "build"
        fb_step = next(s for s in r1_steps if s["effective_role"] == "fallback_unblock")
        assert fb_step["tier"] == "frontier"
        assert fb_step["attempt_cycle"] == 2
        merge_step = next(s for s in r1_steps if s["stage"] == "merge")
        assert merge_step["triggered_loopback"] is True
        assert merge_step["loopback_target"] == "plan"
        assert merge_step["findings_counts"]["critical"] == 1
        assert merge_step["findings_counts"]["major"] == 1

        # Live run #3 overlay
        r3 = runs[2]
        assert r3["is_live"] is True
        assert r3["current_stage"] == "build"
        assert len(r3["steps"]) == 2
        assert r3["steps"][0]["stage"] == "plan"
        assert r3["steps"][1]["stage"] == "build"
        assert r3["steps"][1]["is_live"] is True
        assert r3["steps"][1]["decision"] == "running"

        # Cross-run transitions (Refinement -> Run #1, Run #1 -> Run #2, Run #2 -> Run #3)
        transitions = data["transitions"]
        assert len(transitions) == 3
        assert transitions[0]["kind"] == "refined"
        assert "Refined" in transitions[0]["label"]
        assert transitions[1]["kind"] == "merge_changes_requested"
        assert "round 1/3" in transitions[1]["label"]
        assert "1 critical, 1 major findings" in transitions[1]["reason"]
        assert transitions[2]["kind"] == "escalation_retry"
        assert "Token cap exceeded" in transitions[2]["label"]

        # Non-existent issue returns 404
        assert client.get("/api/issues/99999/lifecycle").status_code == 404
    finally:
        runtime.close()


def test_demo_issue_lifecycle_endpoint() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        client = TestClient(create_app(runtime))

        # Issue #2 has full seeded lifecycle: Refined -> Run #1 (Sec Review loopback + Fallback Unblock
        # + Merge Gate request_changes) -> Run #2 Rework -> Merge Gate approve & PR Merged
        resp = client.get("/api/issues/2/lifecycle")
        assert resp.status_code == 200
        lc = resp.json()

        assert lc["issue_number"] == 2
        assert lc["issue_state"] == "closed"
        assert lc["pr_number"] is not None
        assert lc["pr_state"] == "merged"
        assert lc["total_runs"] == 2
        assert lc["total_rework_cycles"] == 1
        assert lc["provenance"]["used_fallback_unblock"] is True
        assert lc["provenance"]["used_frontier_merge"] is True
        assert len(lc["refinement_events"]) == 1
        assert lc["refinement_events"][0]["session_id"] == "refine-demo-auth-foundation"

        r1, r2 = lc["runs"]
        assert r1["run_id"] == "issue-2-demo-initial"
        assert r1["is_rework"] is False
        assert r2["run_id"] == "issue-2-demo-rework"
        assert r2["is_rework"] is True
        assert r2["final_status"] == "status:done"

        assert any(
            s["stage"] == "security_review" and s["triggered_loopback"] and s["loopback_target"] == "build"
            for s in r1["steps"]
        )
        assert any(
            s["effective_role"] == "fallback_unblock" and s["tier"] == "frontier"
            for s in r1["steps"]
        )
        assert any(
            s["stage"] == "merge" and s["decision"] == "request_changes"
            for s in r1["steps"]
        )
        assert any(
            s["stage"] == "merge" and s["decision"] == "approve"
            for s in r2["steps"]
        )

        # Transitions connect Refinement -> Run #1 and Merge request_changes -> Rework Run #2
        assert len(lc["transitions"]) == 2
        assert lc["transitions"][0]["kind"] == "refined"
        assert lc["transitions"][1]["kind"] == "merge_changes_requested"
        assert "Rework Run #2" in lc["transitions"][1]["label"]

        # Issue #3 also has seeded initial run explaining why it is in changes-requested
        resp3 = client.get("/api/issues/3/lifecycle")
        assert resp3.status_code == 200
        lc3 = resp3.json()
        assert lc3["total_runs"] == 1
        assert lc3["pr_state"] == "open"
        assert lc3["runs"][0]["final_status"] == "status:changes-requested"
    finally:
        runtime.close()


def test_sse_stream_retry_snapshot_heartbeat_and_clean_shutdown() -> None:
    import asyncio
    import json

    import httpx

    runtime = create_demo_runtime(step_delay_seconds=0.0)
    # Keep system_stats quiet so the idle heartbeat path is exercised deterministically.
    runtime._stats_interval_seconds = 60.0
    app = create_app(runtime, sse_heartbeat_interval_seconds=0.05)

    async def _exercise() -> tuple[str, list[str], list[dict[str, object]]]:
        async def _close_after_heartbeat() -> None:
            # Allow initial snapshot + at least one 50ms heartbeat before shutting down.
            await asyncio.sleep(0.18)
            runtime.close()

        transport = httpx.ASGITransport(app=app)
        closer = asyncio.create_task(_close_after_heartbeat())
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                resp = await client.get("/api/stream")
                assert resp.status_code == 200
                cache_control = resp.headers.get("cache-control", "")
                raw_lines = [line for line in resp.text.splitlines() if line]
        finally:
            await closer

        events = [
            json.loads(line[len("data: ") :])
            for line in raw_lines
            if line.startswith("data: ")
        ]
        return cache_control, raw_lines, events

    try:
        cache_control, lines, events = asyncio.run(_exercise())
        assert "no-cache" in cache_control
        assert "no-transform" in cache_control
        assert "retry: 2000" in lines
        event_types = [str(ev.get("type")) for ev in events]
        assert event_types[0] == "snapshot"
        assert "heartbeat" in event_types
        heartbeats = [ev for ev in events if ev.get("type") == "heartbeat"]
        assert heartbeats and heartbeats[0].get("active_run_ids") == []
        assert "_shutdown" not in event_types
        assert runtime._subscribers == []
    finally:
        runtime.close()


def test_sse_stream_overflow_drains_stale_events_and_emits_resync_snapshot() -> None:
    import asyncio
    import json

    import httpx

    from vibefab.models import RunSummary, StatusLabel

    runtime = create_demo_runtime(step_delay_seconds=0.0)
    runtime._stats_interval_seconds = 60.0
    app = create_app(runtime, sse_heartbeat_interval_seconds=5.0)

    async def _exercise() -> list[dict[str, object]]:
        # Start run-124 before the client connects so initial snapshot includes it
        runtime.handle_pipeline_event(
            {
                "type": "run_started",
                "run_id": "run-124",
                "issue_number": 124,
                "issue_title": "Anchor LocalStorageBackend",
                "branch_name": "vibefab/issue-124",
                "profile": "local",
            }
        )

        async def _trigger_overflow_and_close() -> None:
            # Wait for client subscriber registration
            for _ in range(50):
                if runtime._subscribers:
                    break
                await asyncio.sleep(0.01)
            assert runtime._subscribers

            # Finish run-124 and simultaneously mark/overflow the subscriber queue with stale logs
            summary = RunSummary(
                run_id="run-124",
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
                    "run_id": "run-124",
                    "summary": summary.model_dump(mode="json"),
                }
            )
            for i in range(280):
                runtime.broadcast({"type": "log", "message": f"stale-log-{i}"})
            await asyncio.sleep(0.15)
            runtime.close()

        transport = httpx.ASGITransport(app=app)
        driver = asyncio.create_task(_trigger_overflow_and_close())
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                resp = await client.get("/api/stream")
                assert resp.status_code == 200
                raw_lines = [line for line in resp.text.splitlines() if line]
        finally:
            await driver

        return [
            json.loads(line[len("data: ") :])
            for line in raw_lines
            if line.startswith("data: ")
        ]

    try:
        events = asyncio.run(_exercise())
        snapshots = [ev for ev in events if ev.get("type") == "snapshot"]
        assert len(snapshots) >= 2, f"expected initial + overflow resync snapshot, got {events}"
        assert snapshots[0].get("resync") is not True
        resync_snap = snapshots[-1]
        assert resync_snap.get("resync") is True
        resync_rt = resync_snap["runtime"]
        assert isinstance(resync_rt, dict)
        assert resync_rt["active_runs"] == []
        assert resync_rt["worker_state"] == "idle"
    finally:
        runtime.close()


def test_api_run_issue_blocks_backlog_and_untracked_and_mark_ready_unblocks() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        github = runtime.github
        assert isinstance(github, InMemoryGitHubControlPlane)

        github.create_issue(
            number=90,
            title="Parked backlog story",
            body="## Acceptance Criteria\n- [ ] Do thing\n",
            labels=["story", "status:backlog", "priority:P2"],
        )
        github.create_issue(
            number=91,
            title="Unlabeled story",
            body="## Acceptance Criteria\n- [ ] Do other thing\n",
            labels=["story", "priority:P2"],
        )
        github.create_issue(
            number=92,
            title="Closed backlog story",
            body="Closed without ever running",
            state="closed",
            labels=["story", "status:backlog"],
        )

        client = TestClient(create_app(runtime))

        # Board & detail recognize status:backlog cleanly and exclude closed backlog from Done.
        board = client.get("/api/board?refresh=true").json()
        by_num = {item["number"]: item for item in board["issues"]}
        assert by_num[90]["bucket"] == "untracked"
        assert by_num[90]["status_label"] == "status:backlog"
        assert by_num[91]["bucket"] == "untracked"
        assert by_num[91]["status_label"] is None
        assert 92 not in by_num

        detail_90 = client.get("/api/issues/90").json()
        assert detail_90["status_label"] == "status:backlog"

        # Normal run-issue rejects both status:backlog and unlabeled issues synchronously (HTTP 400).
        resp_backlog = client.post(
            "/api/actions/run-issue",
            json={"issue_number": 90, "force_rework": False},
        )
        assert resp_backlog.status_code == 400
        assert "status:backlog" in resp_backlog.json()["detail"]
        assert github.get_issue(90).labels == ["story", "status:backlog", "priority:P2"]
        assert runtime.get_runtime_state()["worker_state"] == "idle"

        resp_unlabeled = client.post(
            "/api/actions/run-issue",
            json={"issue_number": 91, "force_rework": False},
        )
        assert resp_unlabeled.status_code == 400
        assert "no factory status label" in resp_unlabeled.json()["detail"]
        assert github.get_issue(91).labels == ["story", "priority:P2"]

        # Closed issue cannot be marked ready.
        resp_closed_mark = client.post("/api/issues/92/mark-ready")
        assert resp_closed_mark.status_code == 400

        # Mark ready promotes status:backlog -> status:ready (stripping status:backlog) and unblocks Run.
        mark_90 = client.post("/api/issues/90/mark-ready")
        assert mark_90.status_code == 200
        assert mark_90.json()["status_label"] == "status:ready"
        assert "status:ready" in github.get_issue(90).labels
        assert "status:backlog" not in github.get_issue(90).labels

        run_90 = client.post(
            "/api/actions/run-issue",
            json={"issue_number": 90, "force_rework": False, "profile": "local"},
        )
        assert run_90.status_code == 200
        ov = _wait_for_idle(client)
        assert ov["runtime"]["last_run"]["issue_number"] == 90

        # Explicit allow_unready=True overrides the guard for an unlabeled issue.
        run_91_override = client.post(
            "/api/actions/run-issue",
            json={
                "issue_number": 91,
                "force_rework": False,
                "profile": "local",
                "allow_unready": True,
            },
        )
        assert run_91_override.status_code == 200
        ov2 = _wait_for_idle(client)
        assert ov2["runtime"]["last_run"]["issue_number"] == 91
    finally:
        runtime.close()


def test_cli_run_issue_blocks_backlog_and_supports_allow_unready(monkeypatch: object) -> None:
    from unittest.mock import Mock

    from typer.testing import CliRunner

    from vibefab import cli as cli_mod
    from vibefab.models import GitHubIssue
    from vibefab.orchestrator import FactoryOrchestrator

    runner = CliRunner()
    backlog_issue = GitHubIssue(number=70, title="Backlog story", labels=["story", "status:backlog"])

    orch = object.__new__(FactoryOrchestrator)
    orch.github = Mock()
    orch.github.get_issue.return_value = backlog_issue
    orch.github.find_open_pr_for_issue.return_value = None
    orch._execute_work_item = Mock()  # type: ignore[method-assign]

    monkeypatch.setattr(cli_mod, "_load_config", lambda *_a, **_kw: Mock())  # type: ignore[attr-defined]
    monkeypatch.setattr(cli_mod, "FactoryOrchestrator", lambda *_a, **_kw: orch)  # type: ignore[attr-defined]

    res = runner.invoke(cli_mod.app, ["run", "--issue", "70"])
    assert res.exit_code == 1
    assert "status:backlog" in res.output
    orch._execute_work_item.assert_not_called()

    monkeypatch.setattr(cli_mod, "_print_run_summary", lambda *_a, **_kw: None)  # type: ignore[attr-defined]
    res_override = runner.invoke(cli_mod.app, ["run", "--issue", "70", "--allow-unready"])
    assert res_override.exit_code == 0
    orch._execute_work_item.assert_called_once()


def test_system_audit_api_demo_and_refinement_handoff() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        client = TestClient(create_app(runtime))

        # 1. Demo mode ships with a realistic seeded holistic system audit
        list_resp = client.get("/api/system-audits")
        assert list_resp.status_code == 200
        payload = list_resp.json()
        assert payload["target_repo"] == "acme/payment-gateway"
        assert len(payload["audits"]) >= 1
        seeded = payload["audits"][0]
        assert seeded["audit_id"] == "audit-demo-holistic-001"
        assert seeded["overall_grade"] == "C-"
        assert len(seeded["scorecards"]) == 6
        assert len(seeded["findings"]) == 6

        # 2. Fetch full report detail
        detail_resp = client.get(f"/api/system-audits/{seeded['audit_id']}")
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert detail["audit"]["audit_id"] == "audit-demo-holistic-001"

        # 3. Run a fresh holistic audit synchronously in demo mode
        run_resp = client.post(
            "/api/system-audits/run",
            json={"focus_components": ["src/auth/tokens.py"], "async_run": False},
        )
        assert run_resp.status_code == 200
        run_data = run_resp.json()
        assert run_data["started"] is True
        new_audit_id = run_data["audit_id"]
        assert run_data["audit"]["status"] == "completed"
        assert run_data["audit"]["focus_components"] == ["src/auth/tokens.py"]

        # 4. One-click send Critical/High findings to Refinement Studio
        handoff_resp = client.post(
            f"/api/system-audits/{new_audit_id}/send-to-refinement",
            json={"finding_ids": "all_high_critical"},
        )
        assert handoff_resp.status_code == 200
        handoff = handoff_resp.json()
        session_id = handoff["session_id"]
        assert session_id.startswith("refine-")
        assert handoff["session"]["mode"] == "security"
        assert "FIND-001" in handoff["session"]["raw_input"]
        assert "FIND-002" in handoff["session"]["raw_input"]

        # Verify refinement_session_id and status persisted back onto the findings
        linked_ids = {
            f["id"]: f["refinement_session_id"] for f in handoff["audit"]["findings"]
        }
        statuses_after_handoff = {
            f["id"]: f["status"] for f in handoff["audit"]["findings"]
        }
        assert handoff["session"]["source_audit_id"] == new_audit_id
        assert set(handoff["session"]["source_audit_finding_ids"]) == {
            "FIND-001",
            "FIND-002",
            "FIND-003",
            "FIND-004",
        }
        assert linked_ids["FIND-001"] == session_id
        assert linked_ids["FIND-002"] == session_id
        assert linked_ids["FIND-003"] == session_id
        assert linked_ids["FIND-004"] == session_id
        assert linked_ids["FIND-005"] is None
        assert statuses_after_handoff["FIND-001"] == "in_refinement"
        assert statuses_after_handoff["FIND-005"] == "open"

        # Verify the newly created Refinement Studio session is retrievable via API
        sess_resp = client.get(f"/api/refinement/sessions/{session_id}")
        assert sess_resp.status_code == 200
        assert sess_resp.json()["id"] == session_id
        assert sess_resp.json()["source_audit_id"] == new_audit_id

        # 5. Fast-refine & publish the session -> links created issues & moves findings to pending_fix
        fast_resp = client.post(
            f"/api/refinement/sessions/{session_id}/fast-refine",
            json={"async_run": False, "auto_publish": False},
        )
        assert fast_resp.status_code == 200, fast_resp.text

        pub_resp = client.post(
            f"/api/refinement/sessions/{session_id}/publish",
            json={"queue_label": "status:ready", "dry_run": False, "allow_dor_override": True},
        )
        assert pub_resp.status_code == 200, pub_resp.text
        pub_data = pub_resp.json()
        created_nums = [s["number"] for s in pub_data["publish_result"]["story_issues"]]
        assert len(created_nums) >= 1
        assert pub_data["publish_result"]["linked_audit_id"] == new_audit_id

        audit_after_pub = client.get(f"/api/system-audits/{new_audit_id}").json()["audit"]
        by_id_after_pub = {f["id"]: f for f in audit_after_pub["findings"]}
        for fid in ("FIND-001", "FIND-002", "FIND-003", "FIND-004"):
            assert by_id_after_pub[fid]["status"] == "pending_fix"
            assert len(by_id_after_pub[fid]["published_issue_numbers"]) >= 1
            assert set(by_id_after_pub[fid]["published_issue_numbers"]).issubset(set(created_nums))
        assert by_id_after_pub["FIND-005"]["status"] == "open"

        # 6. Also verify explicit finding_ids + bug_report mode alias, then deleting unpublished
        # session restores FIND-005 back to open
        handoff_single = client.post(
            f"/api/system-audits/{new_audit_id}/send-to-refinement",
            json={"finding_ids": ["FIND-005"], "mode": "bug_report"},
        )
        assert handoff_single.status_code == 200
        single_sid = handoff_single.json()["session_id"]
        assert handoff_single.json()["session"]["mode"] == "bug"
        assert (
            {
                f["id"]: f["refinement_session_id"]
                for f in handoff_single.json()["audit"]["findings"]
            }["FIND-005"]
            == single_sid
        )
        assert (
            {f["id"]: f["status"] for f in handoff_single.json()["audit"]["findings"]}["FIND-005"]
            == "in_refinement"
        )

        del_resp = client.delete(f"/api/refinement/sessions/{single_sid}")
        assert del_resp.status_code == 200
        audit_after_del = client.get(f"/api/system-audits/{new_audit_id}").json()["audit"]
        f5_after_del = {f["id"]: f for f in audit_after_del["findings"]}["FIND-005"]
        assert f5_after_del["refinement_session_id"] is None
        assert f5_after_del["status"] == "open"

        # 7. Unknown audit returns 404
        assert client.get("/api/system-audits/nonexistent-id").status_code == 404
    finally:
        runtime.close()


def test_board_cache_single_flight_and_stale_while_revalidate(tmp_path: Any) -> None:
    import threading
    from pathlib import Path

    from vibefab.audit import AuditStore
    from vibefab.models import GitHubIssue
    from vibefab.ui.runtime import FactoryRuntimeManager

    base_dir = Path(tmp_path)

    # 1. Verify default non-demo TTL is 30.0s
    default_cfg = FactoryConfig(
        target_repo="acme/big-repo",
        state_dir=base_dir / "default-state",
    )
    default_rt = FactoryRuntimeManager(
        config=default_cfg,
        github=InMemoryGitHubControlPlane("acme/big-repo"),
        audit=AuditStore(
            db_path=default_cfg.audit_db_path,
            artifacts_dir=default_cfg.audit_artifacts_dir,
        ),
        demo_mode=False,
    )
    try:
        assert default_rt._board_cache_ttl == 30.0
    finally:
        default_rt.close()

    # 2. Controlled GitHub client to assert single-flight & SWR behavior
    class _CountingGitHub(InMemoryGitHubControlPlane):
        def __init__(self, repo: str) -> None:
            super().__init__(repo)
            self.list_issues_calls = 0
            self.block_event: threading.Event | None = None
            self.entered_event: threading.Event | None = None

        def list_issues(self, state: str = "all") -> list[GitHubIssue]:
            self.list_issues_calls += 1
            if self.entered_event is not None:
                self.entered_event.set()
            if self.block_event is not None:
                self.block_event.wait(timeout=5.0)
            return super().list_issues(state=state)

    gh = _CountingGitHub("acme/big-repo")
    gh.create_issue(
        number=1,
        title="Initial issue",
        body="Body",
        labels=["story", "status:ready"],
    )
    cfg = FactoryConfig(
        target_repo="acme/big-repo",
        state_dir=base_dir / "swr-state",
    )
    runtime = FactoryRuntimeManager(
        config=cfg,
        github=gh,
        audit=AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir),
        demo_mode=False,
        board_cache_ttl_seconds=0.15,
        board_updated_debounce_seconds=0.2,
    )

    events: list[dict[str, Any]] = []
    events_lock = threading.Lock()
    orig_broadcast = runtime.broadcast

    def _capture(ev: dict[str, Any]) -> None:
        with events_lock:
            events.append(ev)
        orig_broadcast(ev)

    runtime.broadcast = _capture  # type: ignore[method-assign]
    try:
        # 2a. Cold-cache single-flight deduplication: 4 concurrent callers -> 1 GitHub fetch
        gh.entered_event = threading.Event()
        gh.block_event = threading.Event()
        results: list[dict[str, Any]] = []
        errors: list[BaseException] = []

        def _fetch() -> None:
            try:
                results.append(runtime.get_board(force_refresh=False))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=_fetch) for _ in range(4)]
        for t in threads:
            t.start()
        assert gh.entered_event.wait(timeout=2.0)
        time.sleep(0.05)  # allow sibling threads to join the same flight
        gh.block_event.set()
        for t in threads:
            t.join(timeout=3.0)

        assert not errors
        assert len(results) == 4
        assert gh.list_issues_calls == 1
        assert all(not r.get("stale") for r in results)
        assert all(len(r["issues"]) == 1 for r in results)

        # 2b. Fresh cache hit makes zero GitHub calls
        gh.entered_event = None
        gh.block_event = None
        cached_board = runtime.get_board(force_refresh=False)
        assert gh.list_issues_calls == 1
        assert not cached_board.get("stale")

        # 2c. After TTL expiry, SWR returns stale immediately & runs ONE background refresh
        time.sleep(0.18)
        gh.create_issue(
            number=2,
            title="Second issue added after expiry",
            body="Body",
            labels=["story", "status:ready"],
        )
        gh.entered_event = threading.Event()
        gh.block_event = threading.Event()

        t0 = time.monotonic()
        stale_1 = runtime.get_board(force_refresh=False)
        stale_2 = runtime.get_board(force_refresh=False)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f"SWR call blocked unexpectedly ({elapsed:.2f}s)"
        assert stale_1.get("stale") is True
        assert stale_2.get("stale") is True
        assert len(stale_1["issues"]) == 1

        assert gh.entered_event.wait(timeout=2.0)
        assert gh.list_issues_calls == 2, "concurrent stale hits must share one background refresh"

        # Release background refresh and wait for cache_refresh broadcast
        gh.block_event.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with events_lock:
                if any(
                    e.get("type") == "board_updated" and e.get("source") == "cache_refresh"
                    for e in events
                ):
                    break
            time.sleep(0.02)
        else:
            raise AssertionError("Expected board_updated cache_refresh broadcast after SWR")

        fresh = runtime.get_board(force_refresh=False)
        assert not fresh.get("stale")
        assert len(fresh["issues"]) == 2
        assert gh.list_issues_calls == 2

        # 2d. Explicit force_refresh=True bypasses fresh cache and returns latest synchronously
        gh.entered_event = None
        gh.block_event = None
        gh.create_issue(
            number=3,
            title="Third issue",
            body="Body",
            labels=["story", "status:ready"],
        )
        forced = runtime.get_board(force_refresh=True)
        assert not forced.get("stale")
        assert len(forced["issues"]) == 3
        assert gh.list_issues_calls == 3

        # 2e. clear_stale=True (repo switch) drops stale cache so next read fetches synchronously
        runtime.invalidate_board_cache(clear_stale=True)
        after_clear = runtime.get_board(force_refresh=False)
        assert not after_clear.get("stale")
        assert gh.list_issues_calls == 4

        # 2f. Debounced board_updated coalesces rapid mutations
        with events_lock:
            events.clear()
        runtime._board_updated_last_broadcast = 0.0
        for _ in range(5):
            runtime._broadcast_board_updated(source="rapid")
        time.sleep(0.35)
        with events_lock:
            rapid_events = [
                e for e in events if e.get("type") == "board_updated" and e.get("source") == "rapid"
            ]
        # Leading edge + single trailing edge = 2 broadcasts for 5 rapid calls
        assert len(rapid_events) == 2
    finally:
        runtime.close()


def test_refinement_sessions_list_returns_lightweight_summaries_vs_full_detail(
    tmp_path: Any,
) -> None:
    import json
    from pathlib import Path

    from vibefab.audit import AuditStore
    from vibefab.models import TokenUsage
    from vibefab.refinement.models import (
        CreatedIssueRef,
        DoRAuditReport,
        DoRGateResult,
        DraftEpic,
        DraftStory,
        GroundingReport,
        PublishResult,
        RefinementDraft,
        RefinementTurnRecord,
        StoryDoRReport,
    )
    from vibefab.ui.runtime import FactoryRuntimeManager

    base_dir = Path(tmp_path)
    cfg = FactoryConfig(
        target_repo="acme/big-repo",
        state_dir=base_dir / "refine-state",
    )
    runtime = FactoryRuntimeManager(
        config=cfg,
        github=InMemoryGitHubControlPlane("acme/big-repo"),
        audit=AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir),
        demo_mode=True,
    )
    broadcast_events: list[dict[str, Any]] = []
    orig_broadcast = runtime.broadcast

    def _capture(ev: dict[str, Any]) -> None:
        broadcast_events.append(ev)
        orig_broadcast(ev)

    runtime.broadcast = _capture  # type: ignore[method-assign]
    try:
        created = runtime.create_refinement_session(
            {
                "title": "Large Initiative",
                "raw_input": "X" * 8000,
                "mode": "idea",
                "grill_enabled": True,
                "adr_policy": "adr_pr_first",
            }
        )
        sid = created["id"]
        sess = runtime.refinement_store.get_session(sid)
        assert sess is not None
        sess.stage = "published"
        sess.grounding = GroundingReport(
            repo_full_name="acme/big-repo",
            base_branch="main",
            base_sha="abc1234",
            summary="G" * 5000,
        )
        sess.draft = RefinementDraft(
            epic=DraftEpic(create_epic=True, title="Big Epic", summary="E" * 2000),
            stories=[
                DraftStory(
                    key=f"S{i}",
                    title=f"Story {i}",
                    problem_goal="P" * 1500,
                    target_modules=[f"src/mod_{i}.py"],
                    acceptance_criteria=[f"AC {i}"],
                )
                for i in range(1, 5)
            ],
            rationale="R" * 2000,
        )
        sess.dor_report = DoRAuditReport(
            overall_passed=True,
            failing_gate_count=0,
            warning_gate_count=0,
            stories=[
                StoryDoRReport(
                    story_key="S1",
                    passed=True,
                    gates=[
                        DoRGateResult(
                            gate_id=1,
                            status="pass",
                            source="auditor",
                            evidence="OK " * 500,
                        )
                    ],
                )
            ],
            summary="All passed",
            auditor_model="gemini-4-neon",
        )
        sess.publish_result = PublishResult(
            dry_run=False,
            epic_issue=CreatedIssueRef(
                key="EPIC", number=100, title="Big Epic", html_url="https://example.com/100", is_epic=True
            ),
            story_issues=[
                CreatedIssueRef(
                    key=f"S{i}",
                    number=100 + i,
                    title=f"Story {i}",
                    html_url=f"https://example.com/{100 + i}",
                    is_epic=False,
                )
                for i in range(1, 5)
            ],
        )
        sess.activities = [
            {
                "stage": "slicing",
                "kind": "tool",
                "label": f"Tool step {i} " + ("D" * 150),
                "status": "ok",
                "timestamp": "2026-01-01T00:00:00+00:00",
            }
            for i in range(60)
        ]
        sess.total_usage = TokenUsage(prompt_tokens=1200, completion_tokens=400, estimated_cost_usd=0.02)
        runtime.refinement_store.save_session(sess)
        runtime.refinement_store.record_turn(
            RefinementTurnRecord(
                session_id=sid,
                stage="slicing",
                provider="antigravity",
                model="gemini-4-neon",
                effort="high",
            )
        )

        client = TestClient(create_app(runtime))

        # 1. Default GET /api/refinement/sessions returns lightweight summaries
        summary_resp = client.get("/api/refinement/sessions")
        assert summary_resp.status_code == 200
        summary_bytes = len(summary_resp.content)
        summary_items = summary_resp.json()["sessions"]
        assert len(summary_items) == 1
        item = summary_items[0]

        for required_key in (
            "id",
            "title",
            "mode",
            "stage",
            "active_stage_running",
            "repo_full_name",
            "source_issue_number",
            "provider",
            "model",
            "effort",
            "grill_enabled",
            "adr_policy",
            "last_error",
            "created_at",
            "updated_at",
            "story_count",
            "dor_passed",
            "published_issue_count",
            "total_usage",
        ):
            assert required_key in item, f"Missing summary field {required_key}"

        for excluded_key in (
            "grounding",
            "refinement",
            "draft",
            "dor_report",
            "publish_result",
            "turns",
            "activities",
            "raw_input",
        ):
            assert excluded_key not in item, f"Summary unexpectedly embedded bulky key {excluded_key}"

        assert item["story_count"] == 4
        assert item["dor_passed"] is True
        assert item["published_issue_count"] == 5  # 1 epic + 4 stories
        assert item["total_usage"]["prompt_tokens"] == 1200

        # 2. Backward-compatible ?summary=false and GET /api/refinement/sessions/{id} return full detail
        full_list_resp = client.get("/api/refinement/sessions?summary=false")
        assert full_list_resp.status_code == 200
        full_list_bytes = len(full_list_resp.content)
        assert summary_bytes < full_list_bytes / 10

        detail_resp = client.get(f"/api/refinement/sessions/{sid}")
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert detail["grounding"] is not None
        assert len(detail["draft"]["stories"]) == 4
        assert detail["dor_report"]["overall_passed"] is True
        assert len(detail["activities"]) == 60
        assert len(detail["turns"]) == 1

        # 3. SSE refinement_session_updated broadcasts lightweight summary (no bulky blobs)
        broadcast_events.clear()
        runtime._broadcast_refinement_session(detail)
        assert len(broadcast_events) == 1
        sse_sess = broadcast_events[0]["session"]
        assert "grounding" not in sse_sess
        assert "draft" not in sse_sess
        assert "turns" not in sse_sess
        assert "activities" not in sse_sess
        assert sse_sess["story_count"] == 4
        assert sse_sess["dor_passed"] is True
        assert sse_sess["published_issue_count"] == 5
        assert len(json.dumps(broadcast_events[0])) < 1500
    finally:
        runtime.close()


def test_backlog_intake_context_defaults_and_legacy_dor_endpoints(tmp_path: Any) -> None:
    from pathlib import Path

    from vibefab.audit import AuditStore
    from vibefab.ui.runtime import FactoryRuntimeManager

    cfg = FactoryConfig(
        target_repo="acme/intake-app",
        default_branch="main",
        state_dir=Path(tmp_path) / ".state",
    )
    gh = InMemoryGitHubControlPlane(repo="acme/intake-app")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=cfg, github=gh, audit=audit, demo_mode=True)
    try:
        client = TestClient(create_app(runtime))

        ctx = client.get("/api/refinement/context").json()
        assert ctx["grounding_mode"] == "deterministic"
        assert ctx["refinement_depth"] == "fast"
        assert ctx["require_cold_dor_audit"] is False
        assert ctx["enable_legacy_dor_audit"] is False

        # Quick Draft -> Publish directly without cold DoR audit
        created = client.post(
            "/api/refinement/sessions",
            json={
                "title": "Add Google Drive Storage Driver",
                "raw_input": "Implement StorageBackend for Google Drive with resumable upload.",
                "mode": "idea",
                "refinement_depth": "fast",
                "grill_enabled": False,
            },
        ).json()
        sid = created["id"]

        drafted = client.post(
            f"/api/refinement/sessions/{sid}/fast-refine",
            json={"auto_publish": False},
        )
        assert drafted.status_code == 200
        assert drafted.json()["stage"] == "ready_to_publish"

        pub = client.post(
            f"/api/refinement/sessions/{sid}/publish",
            json={"queue_label": "status:ready", "dry_run": False},
        )
        assert pub.status_code == 200
        assert pub.json()["session"]["stage"] == "published"
        assert len(pub.json()["publish_result"]["story_issues"]) >= 1

        # Legacy endpoints remain callable on an unpublished session
        sid2 = client.post(
            "/api/refinement/sessions",
            json={"title": "Legacy Endpoint Check", "raw_input": "Verify legacy audit.", "mode": "bug"},
        ).json()["id"]
        assert client.post(f"/api/refinement/sessions/{sid2}/fast-refine", json={"auto_publish": False}).status_code == 200
        assert client.post(f"/api/refinement/sessions/{sid2}/dor-audit", json={}).status_code == 200
        assert client.post(f"/api/refinement/sessions/{sid2}/auto-fix", json={}).status_code == 200
    finally:
        runtime.close()


def test_board_returns_empty_payload_when_target_repo_unselected(tmp_path: Path) -> None:
    from vibefab.audit import AuditStore
    from vibefab.ui.runtime import FactoryRuntimeManager

    cfg = FactoryConfig(target_repo="", state_dir=tmp_path / ".factory-state")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=cfg, audit=audit, demo_mode=False)
    try:
        client = TestClient(create_app(runtime))
        resp = client.get("/api/board")
        assert resp.status_code == 200
        data = resp.json()
        assert data["issues"] == []
        assert data["counts"]["ready_eligible"] == 0
    finally:
        runtime.close()


def test_runtime_tracks_and_hydrates_skipped_stages_after_frontier_assist(tmp_path: Path) -> None:
    from vibefab.audit import AuditStore
    from vibefab.models import RoleName, RunSummary, StatusLabel, TokenUsage
    from vibefab.ui.runtime import FactoryRuntimeManager

    cfg = FactoryConfig(target_repo="org/repo", state_dir=tmp_path / ".factory-state")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=cfg, audit=audit, demo_mode=False)
    try:
        runtime.handle_pipeline_event(
            {
                "type": "run_started",
                "run_id": "run-skip-1",
                "issue_number": 47,
                "issue_title": "KeyVaultStore",
                "branch_name": "factory/issue-47",
                "is_rework": True,
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "stage_skipped",
                "run_id": "run-skip-1",
                "stages": ["spec"],
                "reason": "Rework run: skipping Spec.",
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "fallback_unblock_started",
                "run_id": "run-skip-1",
                "provider": "antigravity",
                "model": "gemini-4-neon",
                "reason": "Local build stalled",
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "stage_skipped",
                "run_id": "run-skip-1",
                "stages": ["review", "accept"],
                "reason": "Frontier Build Track: skipping redundant local Review and Accept.",
            }
        )
        state = runtime.get_runtime_state()
        assert state["active_run"] is not None
        assert set(state["active_run"]["skipped_stages"].keys()) == {"spec", "review", "accept"}

        # If self-heal restarts Frontier assist, downstream review/accept skip flags clear while spec stays skipped
        runtime.handle_pipeline_event(
            {
                "type": "fallback_unblock_started",
                "run_id": "run-skip-1",
                "provider": "antigravity",
                "model": "gemini-4-neon",
                "reason": "Merge self-heal recovery",
            }
        )
        state_retry = runtime.get_runtime_state()
        assert set(state_retry["active_run"]["skipped_stages"].keys()) == {"spec"}

        # Re-skip after second test pass, then finish run
        runtime.handle_pipeline_event(
            {
                "type": "stage_skipped",
                "run_id": "run-skip-1",
                "stages": ["review", "accept"],
                "reason": "Frontier Build Track: skipping redundant local Review and Accept.",
            }
        )
        summary = RunSummary(
            run_id="run-skip-1",
            target_repo="org/repo",
            issue_number=47,
            issue_title="KeyVaultStore",
            is_rework=True,
            final_status=StatusLabel.DONE,
            branch_name="factory/issue-47",
            pr_number=51,
            pr_url="https://github.com/org/repo/pull/51",
            rework_cycles=0,
            usage=TokenUsage(prompt_tokens=100, completion_tokens=50),
            reason="Merged",
        )
        audit.start_run(
            run_id="run-skip-1",
            issue_number=47,
            issue_title="KeyVaultStore",
            is_rework=True,
            branch_name="factory/issue-47",
            target_repo="org/repo",
        )
        audit.record_role_event(
            run_id="run-skip-1",
            role=RoleName.PLAN,
            model="local/qwen4",
            iteration=1,
            decision="proceed",
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5),
            transcript=[],
            structured_output={"summary": "Planned"},
        )
        audit.record_role_event(
            run_id="run-skip-1",
            role=RoleName.FALLBACK_UNBLOCK,
            model="antigravity/gemini-4-neon",
            iteration=2,
            decision="completed",
            usage=TokenUsage(prompt_tokens=50, completion_tokens=25),
            transcript=[],
            structured_output={"summary": "Unblocked"},
        )
        audit.record_role_event(
            run_id="run-skip-1",
            role=RoleName.TEST,
            model="deterministic-qa",
            iteration=3,
            decision="pass",
            usage=TokenUsage(),
            transcript=[],
            structured_output={"summary": "Passed"},
        )
        audit.finish_run(summary)

        runtime.handle_pipeline_event({"type": "run_finished", "run_id": "run-skip-1", "summary": summary.model_dump()})
        finished_state = runtime.get_runtime_state()
        assert finished_state["active_run"] is None
        assert set(finished_state["last_run"]["skipped_stages"].keys()) == {"spec", "review", "accept"}
    finally:
        runtime.close()

    # Restarting runtime hydrates skipped_stages on last_run directly from AuditStore
    restarted = FactoryRuntimeManager(config=cfg, audit=audit, demo_mode=False)
    try:
        hydrated = restarted.get_runtime_state()
        assert hydrated["last_run"] is not None
        assert set(hydrated["last_run"]["skipped_stages"].keys()) == {"spec", "review", "accept"}
        assert "Frontier Build Track" in hydrated["last_run"]["skipped_stages"]["review"]
    finally:
        restarted.close()
