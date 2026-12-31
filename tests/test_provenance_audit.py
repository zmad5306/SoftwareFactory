"""Tests for Local vs. Frontier auditability, provenance classification, agy token normalization, API, PR body, and CLI."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from vibefab.audit import (
    AuditStore,
    aggregate_provenance_summaries,
    classify_role_event,
    compute_run_provenance,
    event_uncached_tokens,
)
from vibefab.cli import app as cli_app
from vibefab.config import FactoryConfig, FallbackConfig
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.graph import render_pr_description
from vibefab.llm import LLMResponse, ToolCallRequest
from vibefab.models import (
    ArchitectOutput,
    DeveloperOutput,
    GitHubIssue,
    RoleName,
    RunSummary,
    StatusLabel,
    TokenUsage,
)
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.uat.antigravity import _extract_usage
from vibefab.ui.runtime import FactoryRuntimeManager
from vibefab.ui.server import create_app

# ---------------------------------------------------------------------------
# 1. RoleName & agy Token Usage Normalization
# ---------------------------------------------------------------------------


def test_role_name_fallback_unblock_normalization() -> None:
    assert RoleName.FALLBACK_UNBLOCK.value == "fallback_unblock"
    assert RoleName.normalize("fallback_unblock") == RoleName.FALLBACK_UNBLOCK
    assert RoleName.normalize("FALLBACK_UNBLOCK") == RoleName.FALLBACK_UNBLOCK
    assert RoleName.normalize("fallback") == RoleName.FALLBACK_UNBLOCK
    assert RoleName.normalize("unblock") == RoleName.FALLBACK_UNBLOCK
    assert RoleName.normalize("rescope") == RoleName.RESCOPER


def test_agy_extract_usage_never_produces_negative_uncached_tokens() -> None:
    # Separate input_tokens < cache_read_tokens (classic agy payload)
    usage = _extract_usage(
        {
            "usage": {
                "input_tokens": 1200,
                "cache_read_tokens": 45_000,
                "output_tokens": 600,
            }
        }
    )
    assert usage.prompt_tokens == 46_200
    assert usage.cached_tokens == 45_000
    assert usage.completion_tokens == 600
    assert usage.prompt_tokens >= usage.cached_tokens
    assert usage.uncached_tokens == 1800

    # Separate input_tokens >= cache_read_tokens with additive total_tokens
    usage_additive = _extract_usage(
        {
            "usage": {
                "input_tokens": 5000,
                "cache_read_tokens": 3000,
                "cache_creation_tokens": 500,
                "output_tokens": 400,
                "total_tokens": 8900,
            }
        }
    )
    assert usage_additive.prompt_tokens == 8500
    assert usage_additive.cached_tokens == 3000
    assert usage_additive.uncached_tokens == 5900

    # Inclusive input_tokens (total_tokens == input_tokens + output_tokens)
    usage_inclusive = _extract_usage(
        {
            "usage": {
                "input_tokens": 5000,
                "cache_read_tokens": 3000,
                "output_tokens": 400,
                "total_tokens": 5400,
            }
        }
    )
    assert usage_inclusive.prompt_tokens == 5000
    assert usage_inclusive.cached_tokens == 3000
    assert usage_inclusive.uncached_tokens == 2400

    # Explicit prompt_tokens erroneously smaller than cached_tokens
    usage_small_prompt = _extract_usage(
        {
            "usage": {
                "prompt_tokens": 900,
                "cached_tokens": 10_000,
                "completion_tokens": 300,
            }
        }
    )
    assert usage_small_prompt.prompt_tokens == 10_900
    assert usage_small_prompt.uncached_tokens == 1200

    # Nested result.usage shape
    usage_nested = _extract_usage(
        {
            "result": {
                "usage": {
                    "input_tokens": 0,
                    "cache_read_tokens": 20_000,
                    "output_tokens": 250,
                }
            }
        }
    )
    assert usage_nested.prompt_tokens == 20_000
    assert usage_nested.cached_tokens == 20_000
    assert usage_nested.uncached_tokens == 250

    # Direct TokenUsage guard even if raw fields have cached > prompt
    raw_guard = TokenUsage(prompt_tokens=100, cached_tokens=9000, completion_tokens=50)
    assert raw_guard.uncached_tokens == 50


# ---------------------------------------------------------------------------
# 2. AuditStore Tier Classification, Legacy Back-Compat, & Aggregation
# ---------------------------------------------------------------------------


def test_classify_role_event_and_legacy_fallback_compat(tmp_path: Path) -> None:
    # Local models (including openai/<ollama-model>)
    assert classify_role_event("build", "openai/qwen4:latest") == ("local", "build")
    assert classify_role_event("spec", "openai/local-model") == ("local", "spec")

    # Deterministic gate
    assert classify_role_event("test", "deterministic-gate") == ("deterministic", "test")
    assert classify_role_event("publish", "") == ("deterministic", "publish")
    assert classify_role_event("publish", "deterministic-publish") == ("deterministic", "publish")

    # Canonical frontier roles
    assert classify_role_event("fallback_unblock", "antigravity/gemini-4-neon (high)") == (
        "frontier",
        "fallback_unblock",
    )
    assert classify_role_event("merge", "antigravity/gemini-4-neon (high)") == (
        "frontier",
        "merge",
    )
    assert classify_role_event("external_uat", "command/review") == ("frontier", "merge")
    assert classify_role_event("rescoper", "antigravity/gemini-4-neon (high)") == (
        "frontier",
        "rescoper",
    )

    # Legacy SQLite compatibility: role="build" with frontier model prefix
    assert classify_role_event("build", "antigravity/gemini-4-neon (high)") == (
        "frontier",
        "fallback_unblock",
    )
    assert classify_role_event("build", "command/unblock-script") == (
        "frontier",
        "fallback_unblock",
    )

    # Legacy SQLite compatibility: role="build" with summary starting with "[Fallback Unblock"
    assert classify_role_event(
        "build",
        "custom-local-wrapper",
        summary="[Fallback Unblock via custom] Fixed tests",
    ) == ("frontier", "fallback_unblock")

    # Legacy artifact file peek when summary is on disk
    artifact = tmp_path / "03_build.json"
    artifact.write_text(
        json.dumps(
            {
                "role": "build",
                "model": "custom-wrapper",
                "structured_output": {
                    "summary": "[Fallback Unblock via custom/model] Fixed build"
                },
                "transcript": [],
            }
        ),
        encoding="utf-8",
    )
    assert classify_role_event("build", "custom-wrapper", transcript_path=str(artifact)) == (
        "frontier",
        "fallback_unblock",
    )

    # Event uncached token guard for legacy negative-prone rows
    assert (
        event_uncached_tokens(
            {"prompt_tokens": 500, "cached_tokens": 4000, "completion_tokens": 120}
        )
        == 120
    )


def test_audit_store_per_run_and_aggregate_provenance(tmp_path: Path) -> None:
    store = AuditStore(db_path=tmp_path / "audit.sqlite", artifacts_dir=tmp_path / "artifacts")

    # Run 1: 100% local + deterministic test gate
    store.start_run("run-local", 1, "Local story", False, "factory/issue-1", target_repo="org/app")
    store.record_role_event(
        "run-local",
        RoleName.SPEC,
        "openai/qwen4:latest",
        1,
        "proceed",
        TokenUsage(prompt_tokens=2000, cached_tokens=500, completion_tokens=300),
        [],
        {"decision": "proceed"},
    )
    store.record_role_event(
        "run-local",
        RoleName.BUILD,
        "openai/qwen4:latest",
        2,
        "completed",
        TokenUsage(prompt_tokens=6000, cached_tokens=2000, completion_tokens=1200),
        [],
        {"summary": "Implemented feature"},
    )
    store.record_role_event(
        "run-local",
        RoleName.TEST,
        "deterministic-gate",
        3,
        "pass",
        TokenUsage(),
        [],
        {"decision": "pass"},
    )
    store.finish_run(
        RunSummary(
            run_id="run-local",
            target_repo="org/app",
            issue_number=1,
            issue_title="Local story",
            is_rework=False,
            final_status=StatusLabel.READY_FOR_MERGE,
            usage=TokenUsage(prompt_tokens=8000, cached_tokens=2500, completion_tokens=1500),
        )
    )

    # Run 2: Legacy fallback unblock row (role="build" + model="antigravity/...") + frontier merge
    store.start_run(
        "run-legacy-fb", 2, "Legacy unblocked", False, "factory/issue-2", target_repo="org/app"
    )
    store.record_role_event(
        "run-legacy-fb",
        RoleName.BUILD,
        "openai/qwen4:latest",
        1,
        "fail",
        TokenUsage(prompt_tokens=4000, cached_tokens=1000, completion_tokens=500),
        [],
        {"summary": "Local build failed"},
    )
    # Insert legacy role="build" row with antigravity model directly via SQLite
    with sqlite3.connect(str(store.db_path)) as conn:
        conn.execute(
            """
            INSERT INTO role_events (
                run_id, role, model, iteration, decision,
                prompt_tokens, cached_tokens, completion_tokens,
                estimated_cost_usd, transcript_path, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "run-legacy-fb",
                "build",
                "antigravity/gemini-4-neon (high)",
                2,
                "completed",
                500,  # legacy bug where prompt < cached
                12_000,
                1000,
                0.0,
                "",
                "2026-12-29T00:00:00+00:00",
            ),
        )
    store.record_role_event(
        "run-legacy-fb",
        RoleName.MERGE,
        "antigravity/gemini-4-neon (high)",
        3,
        "approve",
        TokenUsage(prompt_tokens=10_000, cached_tokens=8000, completion_tokens=500),
        [],
        {"verdict": {"decision": "approve"}},
    )
    store.finish_run(
        RunSummary(
            run_id="run-legacy-fb",
            target_repo="org/app",
            issue_number=2,
            issue_title="Legacy unblocked",
            is_rework=False,
            final_status=StatusLabel.DONE,
            usage=TokenUsage(prompt_tokens=14_500, cached_tokens=21_000, completion_tokens=2000),
        )
    )

    # Run 3: Local build + Frontier merge only
    store.start_run(
        "run-merged", 3, "Frontier merged", False, "factory/issue-3", target_repo="org/app"
    )
    store.record_role_event(
        "run-merged",
        RoleName.BUILD,
        "openai/qwen4:latest",
        1,
        "completed",
        TokenUsage(prompt_tokens=5000, cached_tokens=1000, completion_tokens=1000),
        [],
        {"summary": "Built cleanly"},
    )
    store.record_role_event(
        "run-merged",
        RoleName.MERGE,
        "antigravity/gemini-4-neon (high)",
        2,
        "approve",
        TokenUsage(prompt_tokens=3000, cached_tokens=2000, completion_tokens=500),
        [],
        {"verdict": {"decision": "approve"}},
    )
    store.finish_run(
        RunSummary(
            run_id="run-merged",
            target_repo="org/app",
            issue_number=3,
            issue_title="Frontier merged",
            is_rework=False,
            final_status=StatusLabel.DONE,
            usage=TokenUsage(prompt_tokens=8000, cached_tokens=3000, completion_tokens=1500),
        )
    )

    p1 = store.get_run_provenance("run-local")
    assert p1["badge"] == "local_only"
    assert p1["local_calls"] == 2
    assert p1["frontier_calls"] == 0
    assert p1["deterministic_calls"] == 1
    assert p1["local_uncached_tokens"] == (1500 + 300) + (4000 + 1200)
    assert p1["frontier_uncached_tokens"] == 0
    assert p1["local_share_pct"] == 100.0
    assert p1["frontier_share_pct"] == 0.0
    assert p1["used_fallback_unblock"] is False

    p2 = store.get_run_provenance("run-legacy-fb")
    assert p2["badge"] == "frontier_unblocked"
    assert p2["used_fallback_unblock"] is True
    assert p2["used_frontier_merge"] is True
    assert p2["local_calls"] == 1
    assert p2["frontier_calls"] == 2
    assert p2["frontier_calls_by_purpose"] == {
        "plan": 0,
        "fallback_unblock": 1,
        "adversarial_security": 0,
        "merge": 1,
        "rescope": 0,
    }
    assert p2["local_uncached_tokens"] == 3500
    # Legacy row (max(0, 500-12000)+1000 = 1000) + merge (2000+500 = 2500)
    assert p2["frontier_uncached_tokens"] == 3500
    assert p2["frontier_share_pct"] == 50.0
    assert p2["local_share_pct"] == 50.0
    assert p2["frontier_models"] == ["antigravity/gemini-4-neon (high)"]

    p3 = store.get_run_provenance("run-merged")
    assert p3["badge"] == "frontier_merged"
    assert p3["used_fallback_unblock"] is False
    assert p3["used_frontier_merge"] is True

    agg = store.get_aggregate_provenance(target_repo="org/app")
    assert agg["total_runs"] == 3
    assert agg["local_only_runs"] == 1
    assert agg["fallback_unblocked_runs"] == 1
    assert agg["frontier_merged_runs"] == 2
    assert agg["local_calls"] == 4
    assert agg["frontier_calls"] == 3
    assert agg["frontier_calls_by_purpose"] == {
        "plan": 0,
        "fallback_unblock": 1,
        "adversarial_security": 0,
        "merge": 2,
        "rescope": 0,
    }
    assert agg["local_uncached_tokens"] == 7000 + 3500 + 5000
    assert agg["frontier_uncached_tokens"] == 0 + 3500 + 1500
    assert agg["local_share_pct"] + agg["frontier_share_pct"] == 100.0

    # Pure helper check for rescope badge
    rescope_prov = compute_run_provenance(
        [
            {
                "role": "rescoper",
                "model": "antigravity/gemini-4-neon (high)",
                "prompt_tokens": 4000,
                "cached_tokens": 1000,
                "completion_tokens": 500,
            }
        ]
    )
    assert rescope_prov["badge"] == "frontier_rescoped"
    assert rescope_prov["used_frontier_rescope"] is True
    assert aggregate_provenance_summaries([rescope_prov])["frontier_rescoped_runs"] == 1


# ---------------------------------------------------------------------------
# 3. API Endpoints (/api/runs, /api/runs/{run_id}, /api/overview) & Live Runtime
# ---------------------------------------------------------------------------


def test_api_runs_and_overview_expose_provenance(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        target_repo="org/demo",
        state_dir=tmp_path / "state",
        workspaces_dir=tmp_path / "ws",
    )
    gh = InMemoryGitHubControlPlane("org/demo")
    runtime = FactoryRuntimeManager(config=cfg, github=gh, demo_mode=True)
    try:
        runtime.audit.start_run("r-1", 10, "Local task", False, "b1", target_repo="org/demo")
        runtime.audit.record_role_event(
            "r-1",
            RoleName.BUILD,
            "openai/qwen4:latest",
            1,
            "completed",
            TokenUsage(prompt_tokens=3000, cached_tokens=500, completion_tokens=500),
            [],
            {"summary": "Done locally"},
        )
        runtime.audit.finish_run(
            RunSummary(
                run_id="r-1",
                target_repo="org/demo",
                issue_number=10,
                issue_title="Local task",
                is_rework=False,
                final_status=StatusLabel.READY_FOR_MERGE,
                usage=TokenUsage(prompt_tokens=3000, cached_tokens=500, completion_tokens=500),
            )
        )

        runtime.audit.start_run("r-2", 11, "Unblocked task", False, "b2", target_repo="org/demo")
        runtime.audit.record_role_event(
            "r-2",
            RoleName.BUILD,
            "openai/qwen4:latest",
            1,
            "fail",
            TokenUsage(prompt_tokens=2000, cached_tokens=0, completion_tokens=500),
            [],
            {"summary": "Failed locally"},
        )
        runtime.audit.record_role_event(
            "r-2",
            RoleName.FALLBACK_UNBLOCK,
            "antigravity/gemini-4-neon (high)",
            2,
            "completed",
            TokenUsage(prompt_tokens=10_000, cached_tokens=8000, completion_tokens=500),
            [],
            {"summary": "[Fallback Unblock via antigravity/gemini-4-neon] Fixed"},
        )
        runtime.audit.finish_run(
            RunSummary(
                run_id="r-2",
                target_repo="org/demo",
                issue_number=11,
                issue_title="Unblocked task",
                is_rework=False,
                final_status=StatusLabel.READY_FOR_MERGE,
                usage=TokenUsage(prompt_tokens=12_000, cached_tokens=8000, completion_tokens=1000),
            )
        )

        client = TestClient(create_app(runtime))

        runs_resp = client.get("/api/runs?scope=repo")
        assert runs_resp.status_code == 200
        payload = runs_resp.json()
        assert len(payload["runs"]) == 2
        by_id = {r["run_id"]: r for r in payload["runs"]}
        assert by_id["r-1"]["provenance"]["badge"] == "local_only"
        assert by_id["r-2"]["provenance"]["badge"] == "frontier_unblocked"
        assert by_id["r-2"]["provenance"]["used_fallback_unblock"] is True

        summary = payload["provenance_summary"]
        assert summary["total_runs"] == 2
        assert summary["local_only_runs"] == 1
        assert summary["fallback_unblocked_runs"] == 1
        assert summary["local_calls"] == 2
        assert summary["frontier_calls"] == 1
        assert summary["local_uncached_tokens"] == 5500
        assert summary["frontier_uncached_tokens"] == 2500

        detail_resp = client.get("/api/runs/r-2")
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert detail["provenance"]["badge"] == "frontier_unblocked"
        assert detail["run"]["provenance"]["used_fallback_unblock"] is True
        assert [e["tier"] for e in detail["events"]] == ["local", "frontier"]
        assert [e["effective_role"] for e in detail["events"]] == ["build", "fallback_unblock"]
        assert [e["uncached_tokens"] for e in detail["events"]] == [2500, 2500]

        ov_resp = client.get("/api/overview")
        assert ov_resp.status_code == 200
        ov = ov_resp.json()
        assert ov["provenance_summary"]["total_runs"] == 2
        assert ov["provenance_summary"]["fallback_unblocked_runs"] == 1
        assert "fallback_unblock" not in ov["roles"]
    finally:
        runtime.close()


def test_runtime_tracks_live_fallback_unblock_and_provenance(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        target_repo="org/demo",
        state_dir=tmp_path / "state",
        workspaces_dir=tmp_path / "ws",
    )
    runtime = FactoryRuntimeManager(
        config=cfg, github=InMemoryGitHubControlPlane("org/demo"), demo_mode=True
    )
    try:
        runtime.handle_pipeline_event(
            {"type": "run_started", "run_id": "live-1", "issue_number": 42, "issue_title": "Fix bug"}
        )
        runtime.handle_pipeline_event({"type": "stage_started", "run_id": "live-1", "stage": "build"})
        runtime.handle_pipeline_event(
            {
                "type": "step_started",
                "run_id": "live-1",
                "role": "build",
                "model": "openai/qwen4:latest",
                "step": 1,
                "max_steps": 5,
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "step_completed",
                "run_id": "live-1",
                "role": "build",
                "step": 1,
                "max_steps": 5,
                "usage": {"prompt_tokens": 1000, "cached_tokens": 200, "completion_tokens": 200},
                "total_usage": {
                    "prompt_tokens": 1000,
                    "cached_tokens": 200,
                    "completion_tokens": 200,
                    "estimated_cost_usd": 0.0,
                },
            }
        )
        active = runtime.get_runtime_state()["active_run"]
        assert active is not None
        assert active["active_tier"] == "local"
        assert active["provenance"]["local_uncached_tokens"] == 1000

        runtime.handle_pipeline_event(
            {
                "type": "stage_completed",
                "run_id": "live-1",
                "role": "build",
                "stage": "build",
                "model": "openai/qwen4:latest",
                "iteration": 1,
                "decision": "fail",
                "usage": {"prompt_tokens": 1000, "cached_tokens": 200, "completion_tokens": 200},
            }
        )
        # No double counting after stage_completed replaces in-flight tokens
        active = runtime.get_runtime_state()["active_run"]
        assert active is not None
        assert active["provenance"]["local_calls"] == 1
        assert active["provenance"]["local_uncached_tokens"] == 1000

        runtime.handle_pipeline_event(
            {
                "type": "fallback_unblock_started",
                "run_id": "live-1",
                "provider": "antigravity",
                "model": "gemini-4-neon",
                "effort": "high",
                "reason": "Local build failed twice",
            }
        )
        active = runtime.get_runtime_state()["active_run"]
        assert active is not None
        assert active["current_stage"] == "fallback_unblock"
        assert active["active_tier"] == "frontier"
        assert active["fallback_reason"] == "Local build failed twice"
        assert active["provenance"]["used_fallback_unblock"] is True
        assert active["provenance"]["badge"] == "frontier_unblocked"
    finally:
        runtime.close()


# ---------------------------------------------------------------------------
# 4. Graph Integration: FALLBACK_UNBLOCK Role & PR Provenance Body
# ---------------------------------------------------------------------------


def test_render_pr_description_execution_provenance_variants() -> None:
    issue = GitHubIssue(number=7, title="Add parser")
    arch = ArchitectOutput(plan_summary="Implement parser")
    dev = DeveloperOutput(summary="Added parser")

    local_body = render_pr_description(
        issue=issue,
        architect=arch,
        developer=dev,
        review_bundle=None,
        qa=None,
        uat=None,
        rework_cycles=0,
        conflicts_auto_resolved=False,
        provenance={
            "used_fallback_unblock": False,
            "local_models": ["openai/qwen4:latest"],
            "frontier_models": [],
            "local_calls": 5,
            "frontier_calls": 0,
            "local_uncached_tokens": 12_345,
            "frontier_uncached_tokens": 0,
        },
    )
    assert "## Execution Provenance" in local_body
    assert "100% Local (`openai/qwen4:latest`)" in local_body
    assert "`12,345` uncached tokens (5 calls)" in local_body

    unblocked_body = render_pr_description(
        issue=issue,
        architect=arch,
        developer=dev,
        review_bundle=None,
        qa=None,
        uat=None,
        rework_cycles=1,
        conflicts_auto_resolved=False,
        provenance={
            "used_fallback_unblock": True,
            "local_models": ["openai/qwen4:latest"],
            "frontier_models": ["antigravity/gemini-4-neon (high)"],
            "local_calls": 6,
            "frontier_calls": 1,
            "local_uncached_tokens": 15_000,
            "frontier_uncached_tokens": 3200,
        },
    )
    assert "Local (`openai/qwen4:latest`) + Fallback Unblock (`antigravity/gemini-4-neon (high)`)" in unblocked_body
    assert "Frontier: `3,200` uncached tokens (1 calls)" in unblocked_body


def test_node_fallback_unblock_records_distinct_role_and_pr_provenance(
    factory_config: FactoryConfig,
) -> None:
    def _mock_unblock_fix(worktree_path: Path, _prompt: str) -> None:
        (worktree_path / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def divide(a: int, b: int) -> float:\n    return a / b\n",
            encoding="utf-8",
        )
        (worktree_path / "test_calculator.py").write_text(
            "from calculator import add, divide\n\n"
            "def test_add() -> None:\n    assert add(2, 3) == 5\n\n"
            "def test_divide() -> None:\n    assert divide(8, 2) == 4.0\n",
            encoding="utf-8",
        )

    factory_config.fallback = FallbackConfig(
        enabled=True,
        provider="mock",
        model="gemini-4-neon",
        effort="high",
        trigger_after_build_retries=1,
        max_attempts_per_issue=1,
        providers={"mock": {"callback": _mock_unblock_fix, "summary": "Fixed divide"}},
    )
    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add divide function",
        body="Implement divide(a, b).\n",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Spec ok",
                    "acceptance_criteria": ["divide(8, 2) == 4.0"],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Add divide",
                    "files_to_modify": ["calculator.py", "test_calculator.py"],
                    "test_plan": ["pytest"],
                }
            )
        if role == RoleName.BUILD:
            if not any(m.get("role") == "tool" for m in messages):
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"b_{idx}",
                            name="write_file",
                            arguments={
                                "path": "test_calculator.py",
                                "content": "def test_fail():\n    assert False\n",
                            },
                        )
                    ]
                )
            return json_response(
                {
                    "summary": "Still failing",
                    "files_changed": ["test_calculator.py"],
                    "local_checks_passed": False,
                }
            )
        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "Pass"})
        if role == RoleName.CODE_REVIEW:
            return json_response({"decision": "approve", "summary": "LGTM", "findings": []})
        if role == RoleName.ACCEPT:
            return json_response(
                {
                    "decision": "accept",
                    "summary": "Accepted",
                    "criteria_results": [{"criterion": "divide(8, 2) == 4.0", "passed": True}],
                }
            )
        raise AssertionError(f"Unexpected role {role}")

    orch = FactoryOrchestrator(
        config=factory_config,
        github=gh,
        gateway=ScriptedGateway(handler),
    )
    summary = orch.run_issue(issue.number)
    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert summary.pr_number is not None

    events = orch.audit.get_role_events(summary.run_id)
    fb_events = [e for e in events if e["role"] == RoleName.FALLBACK_UNBLOCK.value]
    assert len(fb_events) == 1
    assert fb_events[0]["tier"] == "frontier"
    assert fb_events[0]["model"].startswith("mock/gemini-4-neon")

    prov = orch.audit.get_run_provenance(summary.run_id)
    assert prov["used_fallback_unblock"] is True
    assert prov["badge"] == "frontier_unblocked"
    assert prov["frontier_calls_by_purpose"]["fallback_unblock"] == 1

    pr = gh.find_open_pr_for_issue(issue.number)
    assert pr is not None
    assert "## Execution Provenance" in pr.body
    assert "Fallback Unblock" in pr.body
    assert "mock/gemini-4-neon (high)" in pr.body


# ---------------------------------------------------------------------------
# 5. CLI `factory audit` Output
# ---------------------------------------------------------------------------


def test_cli_audit_displays_tier_provenance_and_summary(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from rich.console import Console

    import vibefab.cli as cli_mod

    monkeypatch.setattr(cli_mod, "console", Console(width=160, force_terminal=False))

    cfg_path = tmp_path / "factory.yml"
    state_dir = tmp_path / "state"
    cfg_path.write_text(
        f"target_repo: org/demo\nstate_dir: {state_dir}\nworkspaces_dir: {tmp_path / 'ws'}\n",
        encoding="utf-8",
    )
    cfg = FactoryConfig.from_yaml(cfg_path)
    store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    store.start_run("cli-run-1", 9, "Audit CLI test", False, "b9", target_repo="org/demo")
    store.record_role_event(
        "cli-run-1",
        RoleName.BUILD,
        "openai/qwen4:latest",
        1,
        "fail",
        TokenUsage(prompt_tokens=2000, cached_tokens=500, completion_tokens=500),
        [],
        {"summary": "Local fail"},
    )
    store.record_role_event(
        "cli-run-1",
        RoleName.FALLBACK_UNBLOCK,
        "antigravity/gemini-4-neon (high)",
        2,
        "completed",
        TokenUsage(prompt_tokens=6000, cached_tokens=4000, completion_tokens=500),
        [],
        {"summary": "[Fallback Unblock] Fixed"},
    )
    store.finish_run(
        RunSummary(
            run_id="cli-run-1",
            target_repo="org/demo",
            issue_number=9,
            issue_title="Audit CLI test",
            is_rework=False,
            final_status=StatusLabel.READY_FOR_MERGE,
            usage=TokenUsage(prompt_tokens=8000, cached_tokens=4500, completion_tokens=1000),
        )
    )

    runner = CliRunner()
    list_res = runner.invoke(cli_app, ["audit", "--config", str(cfg_path)])
    assert list_res.exit_code == 0, list_res.output
    assert "Tier / Provenance" in list_res.output
    assert "Frontier Unblocked" in list_res.output
    assert "Local vs. Frontier Audit Summary" in list_res.output
    assert "1 fallback-unblocked" in list_res.output

    run_res = runner.invoke(
        cli_app, ["audit", "--config", str(cfg_path), "--run-id", "cli-run-1"]
    )
    assert run_res.exit_code == 0, run_res.output
    assert "fallback_unblock" in run_res.output
    assert "frontier" in run_res.output
    assert "Run Provenance" in run_res.output
