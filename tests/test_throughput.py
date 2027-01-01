"""Tests for live tokens/sec telemetry, streaming throughput, and per-issue avg/max persistence."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from vibefab.audit import AuditStore
from vibefab.config import GuardrailsConfig, RoleModelConfig
from vibefab.llm import (
    LiteLLMGateway,
    LLMResponse,
    StreamTokenRateCallback,
    run_bounded_tool_loop,
)
from vibefab.models import RoleName, RunSummary, StatusLabel, ThroughputStats, TokenUsage
from vibefab.safety import CostBudgetTracker
from vibefab.ui.demo import create_demo_runtime
from vibefab.ui.server import create_app


def test_budget_tracker_computes_weighted_avg_and_max_tps() -> None:
    budget = CostBudgetTracker(GuardrailsConfig())
    tps1 = budget.record_throughput(completion_tokens=200, generation_seconds=4.0)
    tps2 = budget.record_throughput(completion_tokens=600, generation_seconds=6.0)
    assert tps1 == 50.0
    assert tps2 == 100.0

    # Weighted average: (200 + 600) / (4.0 + 6.0) = 80.0 tok/s; max = 100.0 tok/s
    stats = budget.throughput
    assert stats.avg_tokens_per_second == 80.0
    assert stats.max_tokens_per_second == 100.0
    assert stats.timed_completion_tokens == 800
    assert stats.generation_seconds == 10.0
    assert stats.samples == 2

    # Live peak above step average updates max without altering weighted average
    budget.record_live_peak(124.5)
    assert budget.throughput.max_tokens_per_second == 124.5
    assert budget.throughput.avg_tokens_per_second == 80.0


def test_audit_store_persists_and_aggregates_per_issue_throughput(tmp_path: Path) -> None:
    db_path = tmp_path / "audit.db"
    artifacts_dir = tmp_path / "artifacts"
    store = AuditStore(db_path=db_path, artifacts_dir=artifacts_dir)

    # Run 1 for issue #42: 400 tokens over 10s (avg 40, max 65)
    store.start_run("run-1", 42, "Add gauge", False, "factory/issue-42", target_repo="acme/app")
    store.finish_run(
        RunSummary(
            run_id="run-1",
            target_repo="acme/app",
            issue_number=42,
            issue_title="Add gauge",
            is_rework=False,
            final_status=StatusLabel.CHANGES_REQUESTED,
            usage=TokenUsage(prompt_tokens=1000, completion_tokens=400),
            throughput=ThroughputStats(
                avg_tokens_per_second=40.0,
                max_tokens_per_second=65.0,
                generation_seconds=10.0,
                timed_completion_tokens=400,
                samples=3,
            ),
        )
    )

    # Run 2 (rework) for issue #42: 600 tokens over 10s (avg 60, max 88.5)
    store.start_run("run-2", 42, "Add gauge", True, "factory/issue-42", target_repo="acme/app")
    store.finish_run(
        RunSummary(
            run_id="run-2",
            target_repo="acme/app",
            issue_number=42,
            issue_title="Add gauge",
            is_rework=True,
            final_status=StatusLabel.READY_FOR_MERGE,
            usage=TokenUsage(prompt_tokens=1200, completion_tokens=600),
            throughput=ThroughputStats(
                avg_tokens_per_second=60.0,
                max_tokens_per_second=88.5,
                generation_seconds=10.0,
                timed_completion_tokens=600,
                samples=4,
            ),
        )
    )

    persisted = store.get_run("run-2")
    assert persisted is not None
    assert persisted.throughput.avg_tokens_per_second == 60.0
    assert persisted.throughput.max_tokens_per_second == 88.5
    assert persisted.throughput.samples == 4

    issue_tp = store.get_issue_throughput(42, target_repo="acme/app")
    assert issue_tp is not None
    # Weighted across both runs: (400 + 600) / (10 + 10) = 50.0 tok/s; max = 88.5 tok/s
    assert issue_tp["avg_tokens_per_second"] == 50.0
    assert issue_tp["max_tokens_per_second"] == 88.5
    assert issue_tp["run_count"] == 2
    assert issue_tp["samples"] == 7

    tp_map = store.get_issues_throughput_map(target_repo="acme/app")
    assert 42 in tp_map
    assert tp_map[42]["avg_tokens_per_second"] == 50.0
    assert tp_map[42]["max_tokens_per_second"] == 88.5


def test_audit_store_migrates_legacy_runs_table(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE runs (
                run_id TEXT PRIMARY KEY,
                issue_number INTEGER NOT NULL,
                issue_title TEXT NOT NULL,
                is_rework INTEGER NOT NULL,
                branch_name TEXT NOT NULL DEFAULT '',
                pr_number INTEGER,
                pr_url TEXT NOT NULL DEFAULT '',
                final_status TEXT NOT NULL,
                rework_cycles INTEGER NOT NULL DEFAULT 0,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                cached_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                reason TEXT NOT NULL DEFAULT '',
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT ''
            )
            """
        )

    store = AuditStore(db_path=db_path, artifacts_dir=tmp_path / "artifacts")
    with sqlite3.connect(str(db_path)) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert {
        "avg_tokens_per_second",
        "max_tokens_per_second",
        "generation_seconds",
        "timed_completion_tokens",
        "tps_samples",
    }.issubset(cols)
    assert store.list_runs() == []


def test_litellm_gateway_complete_stream_assembles_chunks_and_emits_rates() -> None:
    chunks: list[dict[str, Any]] = [
        {"choices": [{"delta": {"reasoning_content": "thinking step "}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": '{"decision": '}, "finish_reason": None}]},
        {
            "choices": [
                {
                    "delta": {
                        "content": '"proceed"}',
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {"name": "read_file", "arguments": '{"path": '},
                            }
                        ],
                    },
                    "finish_reason": None,
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": '"src/app.py"}'},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 48,
                "prompt_tokens_details": {"cached_tokens": 30},
            },
        },
    ]

    # Advance monotonic clock cleanly across chunks so rate callback fires deterministically.
    fake_times = iter([10.0, 10.1, 10.5, 10.9, 11.3, 11.5, 11.6])
    rates: list[tuple[float, int, float]] = []

    with (
        patch("litellm.completion", return_value=iter(chunks)),
        patch("vibefab.llm.time.monotonic", side_effect=lambda: next(fake_times, 11.6)),
    ):
        gw = LiteLLMGateway()
        resp = gw.complete_stream(
            role=RoleName.BUILD,
            model_config=RoleModelConfig(model="openai/local-test", api_base="http://localhost:11434/v1"),
            messages=[{"role": "user", "content": "hi"}],
            on_token_rate=lambda tps, toks, secs: rates.append((tps, toks, secs)),
        )

    assert resp.content == '{"decision": "proceed"}'
    assert resp.reasoning_content == "thinking step "
    assert resp.finish_reason == "tool_calls"
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "read_file"
    assert resp.tool_calls[0].arguments == '{"path": "src/app.py"}'
    assert resp.usage.prompt_tokens == 120
    assert resp.usage.cached_tokens == 30
    assert resp.usage.completion_tokens == 48
    assert resp.generation_seconds > 0
    assert len(rates) >= 1
    assert all(r[0] > 0 for r in rates)


def test_litellm_gateway_complete_stream_falls_back_to_complete_on_error() -> None:
    expected = LLMResponse(
        content="fallback ok",
        usage=TokenUsage(prompt_tokens=10, completion_tokens=20),
        generation_seconds=0.5,
    )
    gw = LiteLLMGateway()
    with (
        patch("litellm.completion", side_effect=RuntimeError("stream unsupported")),
        patch.object(gw, "complete", return_value=expected) as mock_complete,
    ):
        resp = gw.complete_stream(
            role=RoleName.SPEC,
            model_config=RoleModelConfig(model="openai/local-test"),
            messages=[{"role": "user", "content": "hi"}],
        )
    assert resp is expected
    assert mock_complete.call_count == 1


class _StreamingFakeGateway:
    def complete(
        self,
        role: RoleName,
        model_config: RoleModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        return LLMResponse(content="{}", usage=TokenUsage(prompt_tokens=10, completion_tokens=10))

    def complete_stream(
        self,
        role: RoleName,
        model_config: RoleModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        on_token_rate: StreamTokenRateCallback | None = None,
    ) -> LLMResponse:
        if on_token_rate is not None:
            on_token_rate(74.5, 45, 0.6)
            on_token_rate(82.0, 90, 1.1)
        return LLMResponse(
            content='{"ok": true}',
            usage=TokenUsage(prompt_tokens=100, completion_tokens=120),
            generation_seconds=2.0,
            peak_tokens_per_second=82.0,
        )


def test_tool_loop_and_runtime_track_live_and_persisted_throughput() -> None:
    events: list[dict[str, Any]] = []
    budget = CostBudgetTracker(GuardrailsConfig())
    run_bounded_tool_loop(
        gateway=_StreamingFakeGateway(),
        role=RoleName.SPEC,
        model_config=RoleModelConfig(model="openai/qwen3-coder-30b", max_tool_steps=2),
        system_prompt="sys",
        user_prompt="usr",
        budget=budget,
        on_event=events.append,
    )

    rate_events = [e for e in events if e["type"] == "token_rate"]
    completed_events = [e for e in events if e["type"] == "step_completed"]
    assert len(rate_events) == 2
    assert rate_events[-1]["tokens_per_second"] == 82.0
    assert len(completed_events) == 1
    assert completed_events[0]["tokens_per_second"] == 60.0
    assert completed_events[0]["throughput"]["avg_tokens_per_second"] == 60.0
    assert completed_events[0]["throughput"]["max_tokens_per_second"] == 82.0


def test_ui_runtime_and_api_expose_live_and_per_issue_throughput() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        # 1. Verify live state transitions in FactoryRuntimeManager
        runtime.handle_pipeline_event(
            {"type": "run_started", "run_id": "live-1", "issue_number": 4, "issue_title": "Test"}
        )
        runtime.handle_pipeline_event(
            {"type": "step_started", "role": "build", "step": 1, "max_steps": 5, "model": "qwen3"}
        )
        st = runtime.get_runtime_state()
        assert st["active_run"]["throughput"]["streaming_state"] == "prefill"

        runtime.handle_pipeline_event(
            {
                "type": "token_rate",
                "role": "build",
                "step": 1,
                "max_steps": 5,
                "tokens_per_second": 73.4,
                "streamed_tokens": 40,
                "generation_seconds": 0.55,
            }
        )
        st = runtime.get_runtime_state()
        tp = st["active_run"]["throughput"]
        assert tp["streaming_state"] == "generating"
        assert tp["current_tps"] == 73.4
        assert tp["max_tps"] == 73.4
        assert tp["avg_tps"] > 0
        assert tp["recent_points"] == [73.4]

        runtime.handle_pipeline_event(
            {
                "type": "step_completed",
                "role": "build",
                "step": 1,
                "max_steps": 5,
                "elapsed_seconds": 2.0,
                "generation_seconds": 2.0,
                "tokens_per_second": 60.0,
                "usage": {"prompt_tokens": 200, "cached_tokens": 0, "completion_tokens": 120, "estimated_cost_usd": 0.0},
                "throughput": {
                    "avg_tokens_per_second": 60.0,
                    "max_tokens_per_second": 73.4,
                    "generation_seconds": 2.0,
                    "timed_completion_tokens": 120,
                    "samples": 1,
                },
                "tool_call_count": 1,
            }
        )
        st = runtime.get_runtime_state()
        tp = st["active_run"]["throughput"]
        assert tp["streaming_state"] == "idle"
        assert tp["current_tps"] == 0.0
        assert tp["avg_tps"] == 60.0
        assert tp["max_tps"] == 73.4

        runtime.handle_pipeline_event({"type": "run_finished"})

        # 2. Verify REST API payloads expose per-issue avg & max throughput
        client = TestClient(create_app(runtime))
        board = client.get("/api/board").json()
        issue_10 = next(i for i in board["issues"] if i["number"] == 10)
        assert issue_10["throughput"] is not None
        assert issue_10["throughput"]["avg_tokens_per_second"] == 58.4
        assert issue_10["throughput"]["max_tokens_per_second"] == 79.2
        assert board["totals"]["avg_tokens_per_second"] > 0
        assert board["totals"]["max_tokens_per_second"] >= 79.2

        detail = client.get("/api/issues/10").json()
        assert detail["throughput"] is not None
        assert detail["throughput"]["avg_tokens_per_second"] == 58.4
        assert detail["throughput"]["max_tokens_per_second"] == 79.2

        runs_payload = client.get("/api/runs").json()
        assert runs_payload["throughput_summary"] is not None
        assert runs_payload["throughput_summary"]["max_tokens_per_second"] >= 79.2

        # 3. Trigger a simulated run on issue #4 and verify persisted avg/max throughput
        resp = client.post("/api/actions/run-issue", json={"issue_number": 4})
        assert resp.status_code == 200
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if client.get("/api/overview").json()["runtime"]["worker_state"] == "idle":
                break
            time.sleep(0.05)

        issue_4 = client.get("/api/issues/4").json()
        assert issue_4["throughput"] is not None
        assert issue_4["throughput"]["avg_tokens_per_second"] > 0
        assert (
            issue_4["throughput"]["max_tokens_per_second"]
            >= issue_4["throughput"]["avg_tokens_per_second"]
        )
    finally:
        runtime.close()


def test_buffered_tool_call_burst_does_not_inflate_peak_tps() -> None:
    """Server-buffered tool-call dumps (e.g. 5,000 tokens arriving 52ms before [DONE]) must not
    inflate max_tokens_per_second to tens of thousands."""
    budget = CostBudgetTracker(GuardrailsConfig())
    # Normal step: 200 tokens over 2.0s -> 100 tok/s
    budget.record_throughput(completion_tokens=200, generation_seconds=2.0)
    assert budget.throughput.max_tokens_per_second == 100.0

    # Sub-250ms buffered burst artifact (5,000 tokens / 0.052s = 96,153.8 tok/s) must NOT corrupt peak
    budget.record_throughput(completion_tokens=5000, generation_seconds=0.052)
    assert budget.throughput.max_tokens_per_second == 100.0

    # Implausible live peak spike (>2500 tok/s) is also ignored
    budget.record_live_peak(96115.9)
    assert budget.throughput.max_tokens_per_second == 100.0

    # Plausible live peak still updates cleanly
    budget.record_live_peak(148.5)
    assert budget.throughput.max_tokens_per_second == 148.5
