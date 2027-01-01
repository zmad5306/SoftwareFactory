"""Tests for the bounded Self-Assess / Self-Heal gate and 0-token Factory Health analyzer."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response

from vibefab.config import (
    ExternalUATConfig,
    FactoryConfig,
    FallbackConfig,
    RouterConfig,
    SelfHealConfig,
)
from vibefab.factory_health import analyze_factory_health
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.issue_parser import branch_name_for_issue
from vibefab.models import RoleName, RunSummary, StatusLabel, TokenUsage
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.self_heal import (
    SELF_HEAL_COMMENT_MARKER,
    assess_failure_for_self_heal,
    format_needs_human_summary,
)
from vibefab.uat import MockExternalUATProvider
from vibefab.uat.base import ExternalUATRequest
from vibefab.uat.models import UAT_COMMENT_MARKER, UAT_REJECTION_MARKER, ExternalUATVerdict


def test_assess_failure_buckets_respect_frontier_cap_and_flag_factory_bugs() -> None:
    """Classifier distinguishes factory bugs, transient retries, plan mismatches, and Frontier caps."""
    # 1. Hard factory bug -> immediately flags suspected_factory_bug and pauses
    bug = assess_failure_for_self_heal(
        reason="SAFETY_ERROR: Refusing to execute command outside the worktree",
        stage="build",
    )
    assert bug.bucket == "factory_harness_bug"
    assert bug.suspected_factory_bug is True
    assert bug.factory_bug_signature == "sandbox_safety_bug"
    assert bug.heal_action == "escalate_needs_human"
    short, detail = format_needs_human_summary(bug, "SAFETY_ERROR: Refusing")
    assert short.startswith("[Factory Bug]")
    assert "Suspected VibeFab Factory Bug" in detail

    # 2. Transient git/network race -> 0-Frontier retry once, stops after 1 retry
    tr = assess_failure_for_self_heal(
        reason="git push failed: non-fast-forward (failed to push some refs)",
        stage="publish",
        prior_self_heals=0,
        max_self_heals=1,
    )
    assert tr.bucket == "transient_infra"
    assert tr.heal_action == "retry_requeue"
    tr2 = assess_failure_for_self_heal(
        reason="git push failed: non-fast-forward",
        stage="publish",
        prior_self_heals=1,
        max_self_heals=1,
    )
    assert tr2.heal_action == "escalate_needs_human"

    # 3. Zero-edit loop -> flags suspected_factory_bug AND clears cached plan once
    ze = assess_failure_for_self_heal(
        reason="Rework Build exited with zero file modifications on branch.",
        stage="build",
        prior_self_heals=0,
        max_self_heals=1,
    )
    assert ze.bucket == "plan_or_scope_mismatch"
    assert ze.suspected_factory_bug is True
    assert ze.heal_action == "invalidate_plan_and_requeue"

    # 4. Near-finish Merge cap exhaustion -> 1 bounded Frontier assist recovery when under cap
    nf = assess_failure_for_self_heal(
        reason="Exceeded max external UAT rework rounds (3). Last UAT summary: 1-line Windows cfg typo",
        stage="merge",
        is_rework=True,
        has_existing_pr=True,
        prior_self_heals=0,
        max_self_heals=1,
        frontier_builds_today=1,
        max_frontier_builds_per_day=3,
        fallback_enabled=True,
    )
    assert nf.bucket == "near_finish_code"
    assert nf.heal_action == "frontier_assist_recovery"

    # 5. Same near-finish failure when daily Frontier cap is exhausted -> stops to protect budget
    capped = assess_failure_for_self_heal(
        reason="Exceeded max external UAT rework rounds (3).",
        stage="merge",
        is_rework=True,
        has_existing_pr=True,
        prior_self_heals=0,
        max_self_heals=1,
        frontier_builds_today=3,
        max_frontier_builds_per_day=3,
        fallback_enabled=True,
    )
    assert capped.heal_action == "escalate_needs_human"
    assert "daily Frontier" in capped.plain_english_diagnosis

    # 6. Missing required runtime service / env var -> human_decision_required (never spin retries)
    missing_db = assess_failure_for_self_heal(
        reason=(
            "Frontier assist finished, but verification failed: "
            "CONFORMANCE FAILURE: DATABASE_URL must be set to run PostgreSQL conformance tests."
        ),
        stage="fallback_unblock",
        prior_self_heals=0,
        max_self_heals=1,
    )
    assert missing_db.bucket == "human_decision_required"
    assert missing_db.heal_action == "escalate_needs_human"


def test_merge_cap_exhaustion_triggers_single_bounded_self_heal_recovery_and_merges(
    factory_config: FactoryConfig,
) -> None:
    """When Merge hits max_uat_rounds (like #37), Self-Heal runs 1 bounded Frontier assist pass +
    1 extra recovery Merge round and merges cleanly instead of stranding in needs-human."""
    factory_config.guardrails.skip_qa_llm_when_deterministic_passes = True
    factory_config.router = RouterConfig(enabled=False)
    factory_config.self_heal = SelfHealConfig(
        enabled=True,
        max_heals_per_issue=1,
        allow_frontier_assist_recovery=True,
        allow_extra_merge_recovery_round=True,
    )
    factory_config.external_uat = ExternalUATConfig(
        enabled=True,
        run_inline=True,
        auto_merge=True,
        provider="mock",
        max_uat_rounds=2,
    )

    healed_calls: list[str] = []

    def _apply_heal(worktree_path: Path, prompt: str) -> None:
        healed_calls.append(prompt)
        (worktree_path / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def divide(a: int, b: int) -> float:\n    return a / b\n",
            encoding="utf-8",
        )

    factory_config.fallback = FallbackConfig(
        enabled=True,
        provider="mock",
        providers={"mock": {"callback": _apply_heal, "summary": "Fixed final Windows cfg typo"}},
    )

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add divide helper",
        body="Add `divide` to `calculator.py`.",
        labels=[StatusLabel.CHANGES_REQUESTED.value, "priority:P1"],
    )
    pr = gh.open_or_update_pr(
        head_branch=branch_name_for_issue(issue.number, issue.title),
        base_branch="main",
        title=f"[Factory #{issue.number}] Add divide helper",
        body="Initial PR",
    )
    # Already has 2 prior Merge rejections -> next request_changes hits max_uat_rounds=2
    gh.add_pr_comment(pr.number, f"{UAT_COMMENT_MARKER}\n{UAT_REJECTION_MARKER}\nRound 1")
    gh.add_pr_comment(pr.number, f"{UAT_COMMENT_MARKER}\n{UAT_REJECTION_MARKER}\nRound 2")

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> Any:
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Update calculator.py",
                    "files_to_modify": ["calculator.py"],
                    "test_plan": ["pytest -q"],
                }
            )
        if role == RoleName.BUILD:
            if len(messages) == 2:
                from vibefab.llm import LLMResponse, ToolCallRequest

                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="sh_w1",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": "def add(a: int, b: int) -> int:\n    return a + b\n# v1\n",
                            },
                        )
                    ]
                )
            return json_response({"summary": "updated", "files_changed": ["calculator.py"]})
        if role in {RoleName.CODE_REVIEW, RoleName.SECURITY_REVIEW}:
            return json_response({"decision": "approve", "summary": "ok", "findings": []})
        return json_response(
            {"decision": "accept", "summary": "ok", "criteria_results": [], "feedback": ""}
        )

    merge_calls = 0

    def uat_handler(req: ExternalUATRequest) -> ExternalUATVerdict:
        nonlocal merge_calls
        merge_calls += 1
        if merge_calls == 1:
            return ExternalUATVerdict(
                decision="request_changes",
                summary="Single remaining typo at calculator.py:4",
                feedback="Fix divide helper.",
            )
        return ExternalUATVerdict(decision="approve", summary="Recovery pass verified and approved")

    orch = FactoryOrchestrator(
        factory_config,
        github=gh,
        gateway=ScriptedGateway(handler),
        uat_provider=MockExternalUATProvider(handler=uat_handler),
    )
    summary = orch.run_issue(issue.number)
    assert summary.final_status == StatusLabel.DONE
    assert len(healed_calls) == 1
    assert merge_calls == 2
    fresh_issue = gh.get_issue(issue.number)
    assert any(SELF_HEAL_COMMENT_MARKER in c.body for c in fresh_issue.comments)


def test_analyze_factory_health_detects_systemic_bugs_and_waste() -> None:
    """Zero-token Factory Health analyzer surfaces harness bugs, merge exhaustion, and token burn."""
    runs = [
        RunSummary(
            run_id="r1",
            target_repo="org/repo",
            issue_number=37,
            issue_title="Storage",
            branch_name="b",
            is_rework=True,
            final_status=StatusLabel.NEEDS_HUMAN,
            reason="Exceeded max external UAT rework rounds (3).",
            usage=TokenUsage(prompt_tokens=1_200_000, completion_tokens=50_000),
            finished_at="2026-12-31T23:55:00Z",
        ),
        RunSummary(
            run_id="r2",
            target_repo="org/repo",
            issue_number=38,
            issue_title="Server",
            branch_name="b2",
            is_rework=False,
            final_status=StatusLabel.NEEDS_HUMAN,
            reason="[Factory Bug] SAFETY_ERROR: Refusing to execute command outside worktree",
            usage=TokenUsage(prompt_tokens=50_000, completion_tokens=5_000),
            finished_at="2026-12-31T23:59:00Z",
        ),
    ]
    report = analyze_factory_health(runs)
    assert report.status == "critical"
    ids = {a.id for a in report.alerts}
    assert "suspected_factory_bug" in ids
    assert "merge_round_exhaustion" in ids
    assert "needs_human_streak" in ids
    assert "high_token_burn_no_merge" in ids

    healthy = analyze_factory_health(
        [
            RunSummary(
                run_id="r3",
                target_repo="org/repo",
                issue_number=36,
                issue_title="Crypto",
                branch_name="b3",
                is_rework=False,
                final_status=StatusLabel.DONE,
                reason="Merged PR #42",
                usage=TokenUsage(prompt_tokens=100_000, completion_tokens=10_000),
                finished_at="2026-12-31T22:36:00Z",
            )
        ]
    )
    assert healthy.status == "healthy"
    assert healthy.alerts == []


def test_factory_health_dismiss_clears_old_alerts_and_retriggers_on_new_runs(
    tmp_path: Path,
) -> None:
    """Dismissing a Factory Health alert suppresses older runs up to the cutoff, persists across
    restarts, and automatically re-triggers if a newer run hits the same failure."""
    from fastapi.testclient import TestClient

    from vibefab.audit import AuditStore
    from vibefab.config import FactoryConfig
    from vibefab.github_client import InMemoryGitHubControlPlane
    from vibefab.ui.runtime import FactoryRuntimeManager
    from vibefab.ui.server import create_app

    old_bug = RunSummary(
        run_id="r-old-bug",
        target_repo="org/repo",
        issue_number=39,
        issue_title="Pin store",
        branch_name="b",
        is_rework=False,
        final_status=StatusLabel.NEEDS_HUMAN,
        reason="[Factory Bug] failed to parse structured JSON",
        usage=TokenUsage(prompt_tokens=10_000, completion_tokens=500),
        finished_at="2027-01-01T15:11:20+00:00",
    )
    old_merge_cap = RunSummary(
        run_id="r-old-cap",
        target_repo="org/repo",
        issue_number=39,
        issue_title="Pin store",
        branch_name="b",
        is_rework=True,
        final_status=StatusLabel.NEEDS_HUMAN,
        reason="Exceeded max external UAT rework rounds (3).",
        usage=TokenUsage(prompt_tokens=10_000, completion_tokens=500),
        finished_at="2027-01-01T19:04:30+00:00",
    )
    new_bug = RunSummary(
        run_id="r-new-bug",
        target_repo="org/repo",
        issue_number=66,
        issue_title="CLI harden",
        branch_name="b2",
        is_rework=False,
        final_status=StatusLabel.NEEDS_HUMAN,
        reason="[Factory Bug] SAFETY_ERROR: command outside worktree",
        usage=TokenUsage(prompt_tokens=10_000, completion_tokens=500),
        finished_at="2027-01-01T21:00:00+00:00",
    )

    # Dismissing only suspected_factory_bug clears it while leaving merge_round_exhaustion
    rep1 = analyze_factory_health(
        [old_merge_cap, old_bug],
        dismissed_before={"suspected_factory_bug": "2027-01-01T19:30:00+00:00"},
    )
    assert {a.id for a in rep1.alerts} == {"merge_round_exhaustion", "needs_human_streak"}

    # Dismissing "all" clears every existing alert
    rep_all = analyze_factory_health(
        [old_merge_cap, old_bug],
        dismissed_before={"all": "2027-01-01T19:30:00+00:00"},
    )
    assert rep_all.status == "healthy"
    assert rep_all.alerts == []

    # A new run after the cutoff automatically re-triggers suspected_factory_bug
    rep_new = analyze_factory_health(
        [new_bug, old_merge_cap, old_bug],
        dismissed_before={"all": "2027-01-01T19:30:00+00:00"},
    )
    assert rep_new.status == "critical"
    assert [a.id for a in rep_new.alerts] == ["suspected_factory_bug"]
    assert rep_new.alerts[0].run_ids == ["r-new-bug"]

    # End-to-end API + ui_settings persistence across restart
    cfg = FactoryConfig(target_repo="org/repo", state_dir=tmp_path / ".state")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    audit.start_run(
        run_id=old_bug.run_id,
        issue_number=old_bug.issue_number,
        issue_title=old_bug.issue_title,
        branch_name=old_bug.branch_name,
        is_rework=old_bug.is_rework,
        target_repo=old_bug.target_repo,
    )
    audit.finish_run(old_bug)
    gh = InMemoryGitHubControlPlane("org/repo")

    rt1 = FactoryRuntimeManager(config=cfg, github=gh, audit=audit, demo_mode=False)
    try:
        client = TestClient(create_app(rt1))
        assert len(client.get("/api/overview").json()["factory_health"]["alerts"]) == 1
        resp = client.post("/api/factory-health/dismiss", json={"alert_id": "suspected_factory_bug"})
        assert resp.status_code == 200
        assert resp.json()["factory_health"]["status"] == "healthy"
        assert resp.json()["factory_health"]["alerts"] == []
    finally:
        rt1.close()

    # Reload runtime from disk -> dismissal persists!
    rt2 = FactoryRuntimeManager(config=cfg, github=gh, audit=audit, demo_mode=False)
    try:
        client2 = TestClient(create_app(rt2))
        assert client2.get("/api/overview").json()["factory_health"]["alerts"] == []
    finally:
        rt2.close()
