"""Tests for the VibeFab effectiveness, User-Story effort, and Frontier cost-savings dashboard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from vibefab.audit import AuditStore
from vibefab.dashboard import compute_dashboard, price_tokens_usd, resolve_benchmark
from vibefab.models import RoleName, RunSummary, StatusLabel, ThroughputStats, TokenUsage
from vibefab.ui.demo import create_demo_runtime
from vibefab.ui.server import create_app


def _make_store(tmp_path: Path) -> AuditStore:
    return AuditStore(
        db_path=tmp_path / "audit.db",
        artifacts_dir=tmp_path / "runs",
    )


def _record_run(
    store: AuditStore,
    *,
    run_id: str,
    issue_number: int,
    title: str,
    target_repo: str = "acme/app",
    status: StatusLabel = StatusLabel.DONE,
    is_rework: bool = False,
    rework_cycles: int = 0,
    started_at: datetime,
    duration_minutes: float = 5.0,
    events: list[dict[str, Any]],
) -> None:
    store.start_run(
        run_id=run_id,
        issue_number=issue_number,
        issue_title=title,
        is_rework=is_rework,
        branch_name=f"vibefab/issue-{issue_number}",
        target_repo=target_repo,
    )
    total_prompt = 0
    total_cached = 0
    total_comp = 0
    total_cost = 0.0
    for idx, ev in enumerate(events, start=1):
        usage = TokenUsage(
            prompt_tokens=ev.get("prompt_tokens", 0),
            cached_tokens=ev.get("cached_tokens", 0),
            completion_tokens=ev.get("completion_tokens", 0),
            estimated_cost_usd=ev.get("cost", 0.0),
        )
        total_prompt += usage.prompt_tokens
        total_cached += usage.cached_tokens
        total_comp += usage.completion_tokens
        total_cost += usage.estimated_cost_usd
        store.record_role_event(
            run_id=run_id,
            role=ev["role"],
            model=ev["model"],
            iteration=idx,
            decision=ev.get("decision", "approve"),
            usage=usage,
            transcript=[],
            structured_output={"summary": ev.get("summary", "ok")},
        )
    store.finish_run(
        RunSummary(
            run_id=run_id,
            target_repo=target_repo,
            issue_number=issue_number,
            issue_title=title,
            is_rework=is_rework,
            final_status=status,
            branch_name=f"vibefab/issue-{issue_number}",
            pr_number=100 + issue_number if status == StatusLabel.DONE else None,
            pr_url=f"https://github.com/{target_repo}/pull/{100 + issue_number}"
            if status == StatusLabel.DONE
            else "",
            rework_cycles=rework_cycles,
            usage=TokenUsage(
                prompt_tokens=total_prompt,
                cached_tokens=total_cached,
                completion_tokens=total_comp,
                estimated_cost_usd=round(total_cost, 6),
            ),
            throughput=ThroughputStats(
                avg_tokens_per_second=60.0,
                max_tokens_per_second=80.0,
                generation_seconds=20.0,
                timed_completion_tokens=total_comp,
                samples=max(1, len(events)),
            ),
            reason="Completed",
            started_at=started_at.isoformat(),
            finished_at=(started_at + timedelta(minutes=duration_minutes)).isoformat(),
        )
    )


def test_dashboard_empty_store_returns_clean_baseline(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    payload = compute_dashboard(store, scope="repo", target_repo="acme/app", days=30)

    assert payload.verdict.tone == "slate"
    assert payload.effectiveness.total_stories == 0
    assert payload.effectiveness.total_runs == 0
    assert payload.cost_comparison.actual_total_cost_usd == 0.0
    assert payload.cost_comparison.net_savings_usd == 0.0
    assert payload.cost_comparison.cost_per_delivered_story_usd is None
    assert payload.stories == []
    assert payload.timeline == []


def test_dashboard_rolls_up_sub_tasks_into_parent_user_story(tmp_path: Path) -> None:
    """Attempts, LLM turns, rework/merge rounds, and costs roll up to the User Story, not sub-tasks."""
    store = _make_store(tmp_path)
    now = datetime.now(UTC)

    # Parent User Story #10 initially ran and got rescoped into sub-tasks #11 and #12
    _record_run(
        store,
        run_id="run-10-rescope",
        issue_number=10,
        title="Implement OAuth PKCE login flow",
        status=StatusLabel.IN_PROGRESS,
        started_at=now - timedelta(days=1, hours=3),
        duration_minutes=4.0,
        events=[
            {
                "role": RoleName.PLAN,
                "model": "openai/qwen3-coder-30b",
                "decision": "proceed",
                "prompt_tokens": 50_000,
                "cached_tokens": 10_000,
                "completion_tokens": 4_000,
                "cost": 0.0,
            },
            {
                "role": RoleName.RESCOPER,
                "model": "antigravity/gemini-4-neon",
                "decision": "rescope",
                "prompt_tokens": 10_000,
                "cached_tokens": 2_000,
                "completion_tokens": 1_500,
                "cost": 0.04,
            },
        ],
    )
    # Sub-task #11 took 2 attempts (1 rework) + 2 merge rounds
    _record_run(
        store,
        run_id="run-11-init",
        issue_number=11,
        title="PKCE verifier generator",
        status=StatusLabel.CHANGES_REQUESTED,
        rework_cycles=1,
        started_at=now - timedelta(days=1, hours=2),
        duration_minutes=6.0,
        events=[
            {
                "role": RoleName.BUILD,
                "model": "openai/qwen3-coder-30b",
                "decision": "completed",
                "prompt_tokens": 120_000,
                "cached_tokens": 40_000,
                "completion_tokens": 12_000,
                "cost": 0.0,
            },
            {
                "role": RoleName.TEST,
                "model": "openai/qwen3-coder-30b",
                "decision": "fail",
                "prompt_tokens": 20_000,
                "cached_tokens": 5_000,
                "completion_tokens": 1_000,
                "cost": 0.0,
            },
            {
                "role": RoleName.MERGE,
                "model": "claude/claude-sonnet-4-6",
                "decision": "request_changes",
                "prompt_tokens": 15_000,
                "cached_tokens": 5_000,
                "completion_tokens": 1_000,
                "cost": 0.05,
            },
        ],
    )
    _record_run(
        store,
        run_id="run-11-rework",
        issue_number=11,
        title="PKCE verifier generator",
        status=StatusLabel.DONE,
        is_rework=True,
        started_at=now - timedelta(days=1, hours=1),
        duration_minutes=4.0,
        events=[
            {
                "role": RoleName.BUILD,
                "model": "openai/qwen3-coder-30b",
                "decision": "completed",
                "prompt_tokens": 80_000,
                "cached_tokens": 30_000,
                "completion_tokens": 8_000,
                "cost": 0.0,
            },
            {
                "role": RoleName.MERGE,
                "model": "claude/claude-sonnet-4-6",
                "decision": "approve",
                "prompt_tokens": 10_000,
                "cached_tokens": 4_000,
                "completion_tokens": 500,
                "cost": 0.03,
            },
        ],
    )
    # Sub-task #12 succeeded on 1st attempt
    _record_run(
        store,
        run_id="run-12-init",
        issue_number=12,
        title="PKCE token exchange endpoint",
        status=StatusLabel.DONE,
        started_at=now - timedelta(hours=2),
        duration_minutes=5.0,
        events=[
            {
                "role": RoleName.BUILD,
                "model": "openai/qwen3-coder-30b",
                "decision": "completed",
                "prompt_tokens": 100_000,
                "cached_tokens": 40_000,
                "completion_tokens": 10_000,
                "cost": 0.0,
            },
            {
                "role": RoleName.MERGE,
                "model": "claude/claude-sonnet-4-6",
                "decision": "approve",
                "prompt_tokens": 12_000,
                "cached_tokens": 4_000,
                "completion_tokens": 600,
                "cost": 0.03,
            },
        ],
    )

    board_issues = [
        {"number": 10, "title": "Implement OAuth PKCE login flow", "bucket": "done", "split_from": None},
        {"number": 11, "title": "PKCE verifier generator", "bucket": "done", "split_from": 10},
        {"number": 12, "title": "PKCE token exchange endpoint", "bucket": "done", "split_from": 10},
    ]

    payload = compute_dashboard(
        store,
        scope="repo",
        target_repo="acme/app",
        days=30,
        benchmark_id="claude-sonnet-4-6",
        frontier_efficiency=0.65,
        board_issues=board_issues,
    )

    # All 4 runs across #10, #11, #12 collapse into ONE User Story (#10).
    assert payload.effectiveness.total_stories == 1
    assert payload.effectiveness.delivered_stories == 1
    assert payload.effectiveness.total_runs == 4
    assert payload.effectiveness.total_sub_tasks_rolled_up == 2
    assert payload.effectiveness.stories_split_count == 1
    assert payload.effectiveness.avg_attempts_per_story == 4.0
    assert payload.effectiveness.avg_turns_per_story == 9.0
    assert payload.effectiveness.avg_merge_rounds_per_story == 3.0

    story = payload.stories[0]
    assert story.story_number == 10
    assert story.title == "Implement OAuth PKCE login flow"
    assert story.outcome == "delivered"
    assert story.first_pass is False
    assert story.sub_task_count == 2
    assert [st.issue_number for st in story.sub_tasks] == [11, 12]
    assert story.run_attempts == 4
    assert story.llm_turns == 9
    assert story.local_turns == 5
    assert story.frontier_turns == 4
    assert story.rework_rounds == 2  # 1 internal rework_cycle + 1 is_rework run
    assert story.merge_rounds == 3
    assert story.rescopes == 1
    assert story.actual_cost_usd == pytest.approx(0.15, abs=1e-6)
    assert story.net_savings_usd > 0

    # Cumulative timeline endpoints must reconcile exactly with cost_comparison totals.
    assert len(payload.timeline) >= 1
    assert payload.timeline[-1].cumulative_actual_cost_usd == pytest.approx(
        payload.cost_comparison.actual_total_cost_usd, abs=1e-5
    )
    assert payload.timeline[-1].cumulative_frontier_adjusted_cost_usd == pytest.approx(
        payload.cost_comparison.frontier_adjusted_cost_usd, abs=1e-5
    )


def test_dashboard_surfaces_inverse_ineffective_negative_roi_honestly(tmp_path: Path) -> None:
    """When stories stall in Needs Human or burn Frontier spend without shipping, ROI turns negative."""
    store = _make_store(tmp_path)
    now = datetime.now(UTC)

    # Story #1 stalls in needs_human after burning expensive Frontier fallback + merge calls
    _record_run(
        store,
        run_id="run-fail-1",
        issue_number=1,
        title="Complex distributed lock migration",
        status=StatusLabel.NEEDS_HUMAN,
        rework_cycles=3,
        started_at=now - timedelta(hours=3),
        events=[
            {
                "role": RoleName.BUILD,
                "model": "openai/qwen3-coder-30b",
                "decision": "fail",
                "prompt_tokens": 200_000,
                "cached_tokens": 50_000,
                "completion_tokens": 10_000,
                "cost": 0.0,
            },
            {
                "role": RoleName.FALLBACK_UNBLOCK,
                "model": "claude/claude-opus-4-6",
                "decision": "fail",
                "prompt_tokens": 120_000,
                "cached_tokens": 20_000,
                "completion_tokens": 15_000,
                "cost": 0.88,
            },
        ],
    )
    # Story #2 also stalls with unpriced Frontier CLI event (cost=0.0, tokens > 0)
    _record_run(
        store,
        run_id="run-fail-2",
        issue_number=2,
        title="Schema backfill worker",
        status=StatusLabel.NEEDS_HUMAN,
        rework_cycles=2,
        started_at=now - timedelta(hours=1),
        events=[
            {
                "role": RoleName.PLAN,
                "model": "antigravity/gemini-4-neon",
                "decision": "proceed",
                "prompt_tokens": 100_000,
                "cached_tokens": 0,
                "completion_tokens": 10_000,
                "cost": 0.0,  # unpriced CLI call -> should be priced honestly at benchmark
            },
        ],
    )

    payload = compute_dashboard(
        store,
        scope="repo",
        target_repo="acme/app",
        days=30,
        benchmark_id="claude-sonnet-4-6",
        frontier_efficiency=0.65,
    )

    assert payload.verdict.tone == "crimson"
    assert payload.effectiveness.delivered_stories == 0
    assert payload.effectiveness.needs_human_stories == 2
    assert payload.effectiveness.needs_human_rate_pct == 100.0
    assert payload.cost_comparison.unpriced_frontier_events == 1
    expected_unpriced = price_tokens_usd(100_000, 0, 10_000, resolve_benchmark("claude-sonnet-4-6"))
    assert payload.cost_comparison.estimated_unpriced_frontier_cost_usd == pytest.approx(
        expected_unpriced, abs=1e-5
    )
    assert payload.cost_comparison.frontier_adjusted_cost_usd == 0.0
    assert payload.cost_comparison.net_savings_usd < 0
    assert payload.cost_comparison.wasted_cost_usd == pytest.approx(
        payload.cost_comparison.actual_total_cost_usd, abs=1e-5
    )


def test_dashboard_multi_repo_scope_and_benchmark_sensitivity(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    now = datetime.now(UTC)

    for repo, num in (("acme/alpha", 1), ("acme/beta", 1)):
        _record_run(
            store,
            run_id=f"run-{repo.replace('/', '-')}-{num}",
            issue_number=num,
            title=f"Deliver feature in {repo}",
            target_repo=repo,
            status=StatusLabel.DONE,
            started_at=now - timedelta(hours=2),
            events=[
                {
                    "role": RoleName.BUILD,
                    "model": "openai/qwen3-coder-30b",
                    "decision": "completed",
                    "prompt_tokens": 500_000,
                    "cached_tokens": 100_000,
                    "completion_tokens": 40_000,
                    "cost": 0.0,
                },
                {
                    "role": RoleName.MERGE,
                    "model": "claude/claude-sonnet-4-6",
                    "decision": "approve",
                    "prompt_tokens": 10_000,
                    "cached_tokens": 2_000,
                    "completion_tokens": 1_000,
                    "cost": 0.04,
                },
            ],
        )

    repo_only = compute_dashboard(store, scope="repo", target_repo="acme/alpha", days=30)
    all_repos = compute_dashboard(store, scope="all", target_repo="acme/alpha", days=30)
    opus_all = compute_dashboard(
        store,
        scope="all",
        target_repo="acme/alpha",
        days=30,
        benchmark_id="claude-opus-4-6",
        frontier_efficiency=0.65,
    )

    assert repo_only.effectiveness.total_stories == 1
    assert all_repos.effectiveness.total_stories == 2
    assert len(all_repos.repos) == 2
    assert all_repos.verdict.tone == "emerald"
    assert all_repos.effectiveness.first_pass_story_rate_pct == 100.0
    assert opus_all.cost_comparison.net_savings_usd > all_repos.cost_comparison.net_savings_usd


def test_api_dashboard_endpoint_in_demo_mode() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    try:
        app = create_app(runtime)
        client = TestClient(app)

        resp = client.get(
            "/api/dashboard?scope=repo&days=30&benchmark=claude-sonnet-4-6&frontier_efficiency=0.65"
        )
        assert resp.status_code == 200
        body = resp.json()

        assert body["scope"] == "repo"
        assert body["benchmark"]["id"] == "claude-sonnet-4-6"
        assert body["frontier_efficiency"] == 0.65
        assert body["effectiveness"]["total_stories"] >= 3
        assert body["effectiveness"]["total_runs"] >= 4
        assert isinstance(body["stories"], list) and len(body["stories"]) >= 3
        assert isinstance(body["stage_friction"], list) and len(body["stage_friction"]) >= 1
        assert isinstance(body["role_breakdown"], list) and len(body["role_breakdown"]) >= 1
        assert len(body["available_benchmarks"]) == 4
    finally:
        runtime.close()


def test_dashboard_in_progress_cli_plan_is_not_negative_roi(tmp_path: Path) -> None:
    """In-progress stories on a personal CLI plan must not show crimson negative ROI."""
    store = AuditStore(tmp_path / "audit.db", tmp_path / "artifacts")
    store.start_run(
        run_id="run-ip-1",
        issue_number=15,
        issue_title="[User Story] Zero-Knowledge Privacy",
        is_rework=False,
        branch_name="vibefab/issue-15",
        target_repo="acme/veil",
    )
    store.record_role_event(
        run_id="run-ip-1",
        role=RoleName.BUILD,
        model="openai/qwen4:latest",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=500_000, cached_tokens=400_000, completion_tokens=20_000),
        transcript=[],
        structured_output={},
    )
    store.record_role_event(
        run_id="run-ip-1",
        role=RoleName.MERGE,
        model="antigravity/gemini-4-neon (high)",
        iteration=2,
        decision="approve",
        usage=TokenUsage(prompt_tokens=100_000, cached_tokens=50_000, completion_tokens=5_000),
        transcript=[],
        structured_output={},
    )
    store.finish_run(
        RunSummary(
            run_id="run-ip-1",
            target_repo="acme/veil",
            issue_number=15,
            issue_title="[User Story] Zero-Knowledge Privacy",
            is_rework=False,
            branch_name="vibefab/issue-15",
            final_status=StatusLabel.IN_PROGRESS,
            reason="Still running sub-tasks",
        )
    )

    payload = compute_dashboard(store, scope="repo", target_repo="acme/veil", days=30)
    assert payload.cost_comparison.billing_mode == "cli_plan"
    assert payload.cost_comparison.actual_recorded_cost_usd == 0.0
    assert payload.cost_comparison.settled_actual_cost_usd == 0.0
    assert payload.cost_comparison.in_progress_frontier_equiv_cost_usd > 0.0
    assert payload.cost_comparison.net_savings_usd == 0.0
    assert payload.verdict.tone == "slate"
    assert "In Progress" in payload.verdict.label
    assert payload.stories[0].net_savings_usd == 0.0


def test_dashboard_preserved_work_on_delivered_story_is_not_waste(tmp_path: Path) -> None:
    """Prior runs whose committed checkpoints/PR work are preserved and fixed in rework are NOT waste."""
    store = _make_store(tmp_path)
    now = datetime.now(UTC)

    # Attempt 1 builds 90% of the feature (1 failed build retry + 1 passing build + merge request_changes).
    _record_run(
        store,
        run_id="run-20-initial",
        issue_number=20,
        title="Add persistent checkpoint store",
        status=StatusLabel.CHANGES_REQUESTED,
        is_rework=False,
        rework_cycles=0,
        started_at=now - timedelta(hours=3),
        events=[
            {
                "role": RoleName.BUILD,
                "model": "openai/qwen4:latest",
                "decision": "fail",
                "prompt_tokens": 60_000,
                "cached_tokens": 10_000,
                "completion_tokens": 0,  # 50k uncached failed retry
                "cost": 0.0,
            },
            {
                "role": RoleName.BUILD,
                "model": "openai/qwen4:latest",
                "decision": "completed",
                "prompt_tokens": 900_000,
                "cached_tokens": 100_000,
                "completion_tokens": 100_000,  # 900k uncached preserved build work
                "cost": 0.0,
            },
            {
                "role": RoleName.MERGE,
                "model": "claude/claude-sonnet-4-6",
                "decision": "request_changes",
                "prompt_tokens": 20_000,
                "cached_tokens": 0,
                "completion_tokens": 1_000,
                "cost": 0.08,
            },
        ],
    )
    # Attempt 2 (rework) fixes the merge feedback incrementally and ships.
    _record_run(
        store,
        run_id="run-20-rework",
        issue_number=20,
        title="Add persistent checkpoint store",
        status=StatusLabel.DONE,
        is_rework=True,
        rework_cycles=0,
        started_at=now - timedelta(hours=1),
        events=[
            {
                "role": RoleName.BUILD,
                "model": "openai/qwen4:latest",
                "decision": "completed",
                "prompt_tokens": 100_000,
                "cached_tokens": 10_000,
                "completion_tokens": 10_000,  # 100k uncached rework build
                "cost": 0.0,
            },
            {
                "role": RoleName.MERGE,
                "model": "claude/claude-sonnet-4-6",
                "decision": "approve",
                "prompt_tokens": 10_000,
                "cached_tokens": 0,
                "completion_tokens": 500,  # 10.5k uncached rework merge
                "cost": 0.04,
            },
        ],
    )

    payload = compute_dashboard(store, scope="repo", target_repo="acme/app", days=30)
    cc = payload.cost_comparison

    # Story shipped: zero unrecovered/stalled waste.
    assert cc.stalled_cost_usd == 0.0
    assert cc.stalled_uncached_tokens == 0
    assert cc.stalled_tokens_pct == 0.0
    assert cc.wasted_cost_usd == 0.0
    assert cc.wasted_tokens_pct == 0.0

    # Incremental rework overhead counts ONLY the failed build retry (50k) + Run 2 (110.5k),
    # excluding Run 1's 900k preserved build + 21k initial merge.
    assert cc.rework_uncached_tokens == 50_000 + 100_000 + 10_500
    assert cc.rework_cost_usd == pytest.approx(0.04, abs=1e-6)
    assert cc.rework_tokens_pct < 20.0


def test_dashboard_standalone_merge_does_not_inflate_attempts_or_break_first_pass(
    tmp_path: Path,
) -> None:
    """Standalone uat-* merge runs and pending_ci polls do not inflate attempts or break 1st-pass."""
    store = _make_store(tmp_path)
    now = datetime.now(UTC)

    _record_run(
        store,
        run_id="run-21-build",
        issue_number=21,
        title="Add health endpoint",
        status=StatusLabel.READY_FOR_MERGE,
        started_at=now - timedelta(hours=2),
        events=[
            {
                "role": RoleName.BUILD,
                "model": "openai/qwen4:latest",
                "decision": "completed",
                "prompt_tokens": 120_000,
                "cached_tokens": 20_000,
                "completion_tokens": 8_000,
                "cost": 0.0,
            },
            {
                "role": RoleName.TEST,
                "model": "deterministic-gate",
                "decision": "pass",
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "cost": 0.0,
            },
        ],
    )
    _record_run(
        store,
        run_id="uat-21-pending",
        issue_number=21,
        title="Add health endpoint",
        status=StatusLabel.READY_FOR_MERGE,
        started_at=now - timedelta(hours=1, minutes=30),
        events=[
            {
                "role": RoleName.MERGE,
                "model": "deterministic-local-auto-merge",
                "decision": "pending_ci",
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "cost": 0.0,
            },
        ],
    )
    _record_run(
        store,
        run_id="uat-21-merge",
        issue_number=21,
        title="Add health endpoint",
        status=StatusLabel.DONE,
        started_at=now - timedelta(hours=1),
        events=[
            {
                "role": RoleName.MERGE,
                "model": "antigravity/gemini-4-neon (high)",
                "decision": "approve",
                "prompt_tokens": 15_000,
                "cached_tokens": 5_000,
                "completion_tokens": 800,
                "cost": 0.0,
            },
        ],
    )

    payload = compute_dashboard(store, scope="repo", target_repo="acme/app", days=30)
    assert payload.effectiveness.total_stories == 1
    assert payload.effectiveness.delivered_stories == 1
    assert payload.effectiveness.first_pass_story_rate_pct == 100.0
    assert payload.effectiveness.avg_attempts_per_story == 1.0
    assert payload.stories[0].run_attempts == 1
    assert payload.stories[0].merge_rounds == 1
    assert payload.stories[0].first_pass is True

    test_stage = next(s for s in payload.stage_friction if s.stage == "test")
    assert test_stage.tier_primary == "deterministic"
    merge_stage = next(s for s in payload.stage_friction if s.stage == "merge")
    assert merge_stage.total_calls == 1
    assert merge_stage.fail_calls == 0


def test_dashboard_reconciles_timeline_and_repos_with_settled_spend(tmp_path: Path) -> None:
    """In-progress story spend must not cause timeline or repos Net Savings to contradict KPI cards."""
    store = _make_store(tmp_path)
    now = datetime.now(UTC)

    # Story #30 delivered yesterday
    _record_run(
        store,
        run_id="run-30",
        issue_number=30,
        title="Delivered feature",
        status=StatusLabel.DONE,
        started_at=now - timedelta(days=1),
        events=[
            {
                "role": RoleName.BUILD,
                "model": "openai/qwen4:latest",
                "decision": "completed",
                "prompt_tokens": 1_000_000,
                "cached_tokens": 0,
                "completion_tokens": 50_000,
                "cost": 0.0,
            },
            {
                "role": RoleName.MERGE,
                "model": "antigravity/gemini-4-neon (high)",
                "decision": "approve",
                "prompt_tokens": 50_000,
                "cached_tokens": 0,
                "completion_tokens": 2_000,
                "cost": 0.0,
            },
        ],
    )
    # Story #31 actively in progress today with heavy Frontier spend
    _record_run(
        store,
        run_id="run-31",
        issue_number=31,
        title="In-flight feature",
        status=StatusLabel.IN_PROGRESS,
        started_at=now - timedelta(hours=1),
        events=[
            {
                "role": RoleName.PLAN,
                "model": "antigravity/gemini-4-neon (high)",
                "decision": "proceed",
                "prompt_tokens": 400_000,
                "cached_tokens": 0,
                "completion_tokens": 20_000,
                "cost": 0.0,
            },
        ],
    )

    payload = compute_dashboard(store, scope="repo", target_repo="acme/app", days=30)
    cc = payload.cost_comparison

    assert cc.in_progress_frontier_equiv_cost_usd > 0.0
    assert cc.settled_actual_cost_usd < cc.actual_total_cost_usd
    assert payload.timeline[-1].cumulative_actual_cost_usd == pytest.approx(
        cc.settled_actual_cost_usd, abs=1e-5
    )
    assert payload.timeline[-1].cumulative_frontier_adjusted_cost_usd == pytest.approx(
        cc.frontier_adjusted_cost_usd, abs=1e-5
    )
    chart_gap = (
        payload.timeline[-1].cumulative_frontier_adjusted_cost_usd
        - payload.timeline[-1].cumulative_actual_cost_usd
    )
    assert chart_gap == pytest.approx(cc.net_savings_usd, abs=1e-5)
    assert payload.repos[0].net_savings_usd == pytest.approx(cc.net_savings_usd, abs=1e-5)
    assert cc.cost_per_delivered_story_usd == pytest.approx(cc.settled_actual_cost_usd, abs=1e-5)


def test_dashboard_block_resolver_merge_failures_and_nested_subissue_rollup(
    tmp_path: Path,
) -> None:
    """Block Resolver failures, approve_merge_failed, and flattened nested sub-issues are tracked accurately."""
    store = _make_store(tmp_path)
    now = datetime.now(UTC)

    # Grandchild #102 whose direct split_from=#101 was closed/superseded and omitted from board_issues,
    # while root #100 lists #102 in its flattened `sub_issues`.
    _record_run(
        store,
        run_id="resolve-102-1",
        issue_number=102,
        title="Nested leaf sub-task",
        status=StatusLabel.NEEDS_HUMAN,
        is_rework=True,
        started_at=now - timedelta(hours=2),
        events=[
            {
                "role": RoleName.BLOCK_RESOLVER,
                "model": "antigravity/gemini-4-neon (high)",
                "decision": "code_fix_verification_failed",
                "prompt_tokens": 50_000,
                "cached_tokens": 0,
                "completion_tokens": 4_000,
                "cost": 0.0,
            },
        ],
    )
    _record_run(
        store,
        run_id="uat-102-1",
        issue_number=102,
        title="Nested leaf sub-task",
        status=StatusLabel.CHANGES_REQUESTED,
        started_at=now - timedelta(hours=1),
        events=[
            {
                "role": RoleName.MERGE,
                "model": "deterministic-local-auto-merge",
                "decision": "approve_merge_failed",
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "cost": 0.0,
            },
        ],
    )

    board_issues = [
        {
            "number": 100,
            "title": "Root epic story",
            "bucket": "needs_human",
            "split_from": None,
            "sub_issues": [{"number": 102, "title": "Nested leaf sub-task"}],
        },
        {
            "number": 102,
            "title": "Nested leaf sub-task",
            "bucket": "needs_human",
            "split_from": 101,  # intermediate #101 omitted from board_issues
        },
    ]

    payload = compute_dashboard(
        store,
        scope="repo",
        target_repo="acme/app",
        days=30,
        board_issues=board_issues,
    )

    assert payload.effectiveness.total_stories == 1
    story = payload.stories[0]
    assert story.story_number == 100
    assert story.block_resolutions == 1
    assert story.rework_rounds == 0  # block_resolver is not double-counted as PR rework

    br_stage = next(s for s in payload.stage_friction if s.stage == "block_resolver")
    assert br_stage.label == "Block Resolver"
    assert br_stage.fail_calls == 1
    assert br_stage.fail_rate_pct == 100.0

    merge_stage = next(s for s in payload.stage_friction if s.stage == "merge")
    assert merge_stage.fail_calls == 1
    assert payload.effectiveness.merge_first_pass_rate_pct == 0.0


def test_hud_collector_reads_live_dashboard_effectiveness_fields() -> None:
    """HUD snapshot_from_payloads reads live /api/dashboard `effectiveness` metrics accurately."""
    from vibefab.hud.collector import snapshot_from_payloads

    snap = snapshot_from_payloads(
        source_mode="http",
        overview={"target_repo": "acme/app", "active_profile": "local"},
        dashboard={
            "effectiveness": {
                "delivered_stories": 6,
                "story_delivery_rate_pct": 85.7,
                "avg_tokens_per_second": 51.9,
            },
            "cost_comparison": {
                "actual_total_cost_usd": 12.5,
                "net_savings_usd": 48.2,
            },
            "tokens": {"local_share_pct": 83.0},
        },
        factory_online=True,
    )
    assert snap.delivered_count == 6
    assert snap.success_rate_pct == pytest.approx(85.7)
    assert snap.avg_tps == pytest.approx(51.9)
    assert snap.local_share_pct == pytest.approx(83.0)
    assert snap.net_savings_usd == pytest.approx(48.2)

