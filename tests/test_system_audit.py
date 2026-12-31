"""Tests for Holistic Whole-Repository System Audits (storage, runner, handoff, auto-trigger, CLI)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from typer.testing import CliRunner

from vibefab.audit import AuditStore
from vibefab.cli import app as cli_app
from vibefab.config import FactoryConfig, SystemAuditConfig
from vibefab.frontier import (
    FrontierProviderRegistry,
    FrontierTurnRequest,
    FrontierTurnResult,
    MockFrontierProvider,
)
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.models import RunSummary, StatusLabel, TokenUsage
from vibefab.notifications import NotificationService
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.refinement.engine import RefinementEngine
from vibefab.refinement.store import RefinementStore
from vibefab.system_audit import (
    ComponentScorecard,
    SystemAuditEngine,
    SystemAuditFinding,
    SystemAuditReport,
    build_demo_system_audit_report,
)


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "audit@vibefab.test"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "VibeFab Test"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    (repo_dir / "AGENTS.md").write_text("# Repo Guidelines\nFail closed everywhere.\n", encoding="utf-8")
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("def create_app():\n    return {}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(repo_dir), check=True, capture_output=True)
    sha = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return sha


def _make_mock_audit_registry(
    captured_requests: list[FrontierTurnRequest] | None = None,
    payload_override: dict[str, Any] | None = None,
) -> FrontierProviderRegistry:
    default_payload: dict[str, Any] = {
        "overall_grade": "C+",
        "executive_summary": (
            "Cross-PR audit found an unwired rate limiter middleware and an InMemory vs. Postgres "
            "parity gap, alongside strong baseline module boundaries."
        ),
        "scorecards": [
            {
                "component": "src/app.py",
                "grade": "C",
                "strengths": ["Clean module entrypoint"],
                "finding_ids": ["FIND-001"],
            },
            {
                "component": "src/crypto.py",
                "grade": "D",
                "strengths": ["Uses Ed25519"],
                "finding_ids": ["FIND-002"],
            },
        ],
        "findings": [
            {
                "id": "FIND-001",
                "severity": "high",
                "category": "integration_drift",
                "component": "src/app.py",
                "title": "Rate limiter never mounted on router",
                "description": "SlidingWindowLimiter was implemented in PR #10 but never wired into create_app().",
                "evidence_paths": ["src/app.py"],
                "reproduction_or_impact": "Auth endpoints remain unthrottled.",
                "recommended_fix": "Register SlidingWindowLimiter inside create_app().",
            },
            {
                "id": "FIND-002",
                "severity": "critical",
                "category": "adversarial_security",
                "component": "src/crypto.py",
                "title": "Missing tenant AAD binding on token verify",
                "description": "Verifier ignores tenant_id header during signature validation.",
                "evidence_paths": ["src/crypto.py"],
                "reproduction_or_impact": "Cross-tenant token replay succeeds.",
                "recommended_fix": "Bind tenant_id into verified transcript.",
            },
            {
                "id": "FIND-003",
                "severity": "low",
                "category": "test_hygiene",
                "component": "scripts/verify.sh",
                "title": "Silent skip when mypy missing",
                "description": "Script exits 0 if mypy is absent.",
                "evidence_paths": ["scripts/verify.sh"],
                "reproduction_or_impact": "Type errors slip past CI.",
                "recommended_fix": "Exit non-zero when required tools are missing.",
            },
        ],
    }

    def _handler(req: FrontierTurnRequest) -> FrontierTurnResult:
        if captured_requests is not None:
            captured_requests.append(req)
        return FrontierTurnResult(
            provider="mock",
            model=req.model or "mock-frontier",
            effort=req.effort or "high",
            payload=payload_override or default_payload,
            usage=TokenUsage(prompt_tokens=4200, cached_tokens=800, completion_tokens=950, estimated_cost_usd=0.04),
            duration_seconds=0.12,
            skill_used=req.skill_name,
        )

    reg = FrontierProviderRegistry()
    reg.register("mock", lambda opts: MockFrontierProvider(opts, handler=_handler))
    return reg


def test_system_audit_sqlite_and_json_persistence(tmp_path: Path) -> None:
    store = AuditStore(
        db_path=tmp_path / "audit.sqlite",
        artifacts_dir=tmp_path / "runs",
    )
    report = build_demo_system_audit_report(
        target_repo="acme/service",
        commit_sha="abc1234",
        merged_prs_since_last_audit=7,
        trigger="manual",
        audit_id="audit-persist-001",
    )
    artifact_path = store.save_system_audit(report)

    assert artifact_path == tmp_path / "system-audits" / "audit-persist-001.json"
    assert artifact_path.is_file()
    raw_json = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert raw_json["audit_id"] == "audit-persist-001"
    assert len(raw_json["findings"]) == len(report.findings)

    loaded = store.get_system_audit("audit-persist-001")
    assert loaded is not None
    assert loaded.target_repo == "acme/service"
    assert loaded.commit_sha == "abc1234"
    assert loaded.merged_prs_since_last_audit == 7
    assert loaded.overall_grade == "C-"
    assert len(loaded.scorecards) == len(report.scorecards)
    assert len(loaded.findings) == len(report.findings)

    # Link refinement_session_id back onto specific findings and verify both SQLite & JSON update
    updated = store.link_system_audit_findings_to_refinement(
        "audit-persist-001",
        ["FIND-001", "FIND-002"],
        "refine-abc1234567",
    )
    assert updated is not None
    by_id = {f.id: f for f in updated.findings}
    assert by_id["FIND-001"].refinement_session_id == "refine-abc1234567"
    assert by_id["FIND-002"].refinement_session_id == "refine-abc1234567"
    assert by_id["FIND-003"].refinement_session_id is None

    reloaded = store.get_system_audit("audit-persist-001")
    assert reloaded is not None
    assert {f.id: f.refinement_session_id for f in reloaded.findings}["FIND-001"] == "refine-abc1234567"
    json_after = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert json_after["findings"][0]["refinement_session_id"] == "refine-abc1234567"


def test_mock_frontier_audit_execution_worktree_notifications_and_refinement_handoff(
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo"
    head_sha = _init_git_repo(repo_dir)
    # Add a target-repo system-audit overlay skill to verify overlay composition
    overlay_file = repo_dir / ".agents" / "skills" / "vibefab-system-audit" / "SKILL.md"
    overlay_file.parent.mkdir(parents=True, exist_ok=True)
    overlay_file.write_text(
        "---\nname: repo-custom-audit\ndescription: Custom repo audit rules\n---\nCheck custom tenant isolation.\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add overlay"], cwd=str(repo_dir), check=True, capture_output=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    state_dir = tmp_path / ".factory-state"
    cfg = FactoryConfig(
        target_repo="acme/core",
        state_dir=state_dir,
        system_audit=SystemAuditConfig(
            enabled=True,
            provider="mock",
            model="mock-frontier",
            effort="high",
            notify_on_critical_or_high=True,
        ),
    )
    audit_store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    notif_service = NotificationService(
        audit=audit_store,
        config_provider=lambda: cfg.notifications,
    )
    captured_reqs: list[FrontierTurnRequest] = []
    registry = _make_mock_audit_registry(captured_requests=captured_reqs)

    engine = SystemAuditEngine(
        config=cfg,
        audit_store=audit_store,
        repo_path_resolver=lambda _r: repo_dir,
        registry=registry,
        notifications=notif_service,
    )

    events: list[dict[str, Any]] = []
    report = engine.run_audit(
        focus_components=["src/crypto.py"],
        on_event=events.append,
    )

    assert report.status == "completed"
    assert report.commit_sha == head_sha
    assert report.overall_grade == "C+"
    assert len(report.findings) == 3
    # Sorted by severity: critical (FIND-002) -> high (FIND-001) -> low (FIND-003)
    assert [f.id for f in report.findings] == ["FIND-002", "FIND-001", "FIND-003"]
    assert "repo-custom-audit" in report.skill_used
    assert len(captured_reqs) == 1
    req = captured_reqs[0]
    assert req.read_only is True
    assert req.stage == "system_audit"
    assert req.worktree_path != repo_dir  # Ran inside detached read-only audit worktree
    assert "Cross-PR Integration & Wiring" in req.prompt
    assert "External Protocol Reality" in req.prompt
    assert "Check custom tenant isolation." in req.prompt
    assert "src/crypto.py" in req.prompt

    # Live SSE lifecycle events emitted
    ev_types = [e["type"] for e in events]
    assert "system_audit_started" in ev_types
    assert "system_audit_event" in ev_types
    assert "system_audit_completed" in ev_types

    # Notification created because Critical + High findings exist
    notifs = audit_store.list_notifications(target_repo="acme/core")
    assert len(notifs) == 1
    assert notifs[0]["kind"] == "system_audit"
    assert notifs[0]["severity"] == "urgent"
    assert "1 critical, 1 high" in notifs[0]["title"]

    # Send Critical/High findings to Refinement Studio and verify linking
    ref_store = RefinementStore(db_path=cfg.audit_db_path)
    gh = InMemoryGitHubControlPlane(repo="acme/core")
    ref_engine = RefinementEngine(
        config=cfg,
        store=ref_store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _r: repo_dir,
        audit_store=audit_store,
    )
    session, updated_report = engine.send_findings_to_refinement(
        report.audit_id,
        finding_ids="all_high_critical",
        refinement_engine=ref_engine,
    )
    assert session.mode == "security"  # FIND-002 is adversarial_security
    assert "FIND-002" in session.raw_input
    assert "FIND-001" in session.raw_input
    assert "FIND-003" not in session.raw_input
    assert "src/crypto.py" in session.raw_input

    linked = {f.id: f.refinement_session_id for f in updated_report.findings}
    assert linked["FIND-002"] == session.id
    assert linked["FIND-001"] == session.id
    assert linked["FIND-003"] is None

    # Also verify non-security single finding defaults to "bug" mode and accepts "bug_report"
    session_low, updated_report_2 = engine.send_findings_to_refinement(
        report.audit_id,
        finding_ids=["FIND-003"],
        refinement_engine=ref_engine,
        mode="bug_report",
    )
    assert session_low.mode == "bug"
    assert {f.id: f.refinement_session_id for f in updated_report_2.findings}["FIND-003"] == session_low.id


def test_periodic_auto_trigger_every_n_merges_and_epic_complete(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    state_dir = tmp_path / ".factory-state"
    cfg = FactoryConfig(
        target_repo="acme/core",
        state_dir=state_dir,
        system_audit=SystemAuditConfig(
            enabled=True,
            provider="mock",
            model="mock-frontier",
            auto_trigger_every_n_merges=3,
            auto_trigger_on_epic_complete=False,
        ),
    )
    audit_store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    gh = InMemoryGitHubControlPlane(repo="acme/core")
    registry = _make_mock_audit_registry()

    sys_engine = SystemAuditEngine(
        config=cfg,
        audit_store=audit_store,
        repo_path_resolver=lambda _r: repo_dir,
        registry=registry,
    )
    orch = FactoryOrchestrator(
        config=cfg,
        github=gh,
        audit=audit_store,
        system_audit_engine=sys_engine,
    )

    # Record 2 merged runs -> below threshold of 3
    now = datetime.now(UTC)
    last_summary: RunSummary | None = None
    for i in (1, 2):
        ts = (now - timedelta(minutes=10 - i)).isoformat()
        audit_store.start_run(
            run_id=f"run-{i}",
            issue_number=i,
            issue_title=f"Story {i}",
            is_rework=False,
            branch_name=f"vibefab/issue-{i}",
            target_repo="acme/core",
        )
        last_summary = RunSummary(
            run_id=f"run-{i}",
            target_repo="acme/core",
            issue_number=i,
            issue_title=f"Story {i}",
            is_rework=False,
            final_status=StatusLabel.DONE,
            started_at=ts,
            finished_at=ts,
        )
        audit_store.finish_run(last_summary)

    assert last_summary is not None
    assert orch.evaluate_system_audit_trigger(last_summary) is None
    assert orch.maybe_auto_trigger_system_audit(last_summary, blocking=True, repo_path=repo_dir) is None

    # 3rd merged run hits auto_trigger_every_n_merges == 3 -> triggers periodic audit
    ts3 = (now - timedelta(minutes=5)).isoformat()
    audit_store.start_run(
        run_id="run-3",
        issue_number=3,
        issue_title="Story 3",
        is_rework=False,
        branch_name="vibefab/issue-3",
        target_repo="acme/core",
    )
    summary3 = RunSummary(
        run_id="run-3",
        target_repo="acme/core",
        issue_number=3,
        issue_title="Story 3",
        is_rework=False,
        final_status=StatusLabel.DONE,
        started_at=ts3,
        finished_at=ts3,
    )
    audit_store.finish_run(summary3)

    assert orch.evaluate_system_audit_trigger(summary3) == "periodic"
    result = orch.maybe_auto_trigger_system_audit(summary3, blocking=True, repo_path=repo_dir)
    assert isinstance(result, SystemAuditReport)
    assert result.trigger == "periodic"
    assert result.merged_prs_since_last_audit == 3
    assert result.status == "completed"

    # Immediately after completing the audit, merged runs since last audit == 0 -> does not re-trigger
    assert orch.evaluate_system_audit_trigger(summary3) is None

    # Now verify auto_trigger_on_epic_complete when all sibling stories under Parent Epic #50 are closed
    cfg.system_audit.auto_trigger_every_n_merges = 0
    cfg.system_audit.auto_trigger_on_epic_complete = True
    gh.create_issue(
        number=50,
        title="[Epic] Auth Hardening",
        body="Epic tracking issue",
        labels=["epic"],
    )
    gh.create_issue(
        number=51,
        title="[Story] S1",
        body="Parent Epic: #50\n\nDetails",
        state="closed",
        labels=["story", "status:done"],
    )
    gh.create_issue(
        number=52,
        title="[Story] S2",
        body="Parent Epic: #50\n\nDetails",
        state="open",
        labels=["story", "status:in-progress"],
    )
    summary51 = RunSummary(
        run_id="run-51",
        target_repo="acme/core",
        issue_number=51,
        issue_title="[Story] S1",
        is_rework=False,
        final_status=StatusLabel.DONE,
    )
    # Story #52 is still open -> should not fire
    assert orch.evaluate_system_audit_trigger(summary51) is None

    # Close Story #52 -> Epic #50 is now complete!
    gh.close_issue(52)
    summary52 = RunSummary(
        run_id="run-52",
        target_repo="acme/core",
        issue_number=52,
        issue_title="[Story] S2",
        is_rework=False,
        final_status=StatusLabel.DONE,
    )
    assert orch.evaluate_system_audit_trigger(summary52) == "epic_complete"


def test_cli_audit_subcommands_and_legacy_audit(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    state_dir = tmp_path / ".factory-state"
    cfg_path = tmp_path / "vibefab.yml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "target_repo": "acme/cli-repo",
                "state_dir": str(state_dir),
                "system_audit": {
                    "enabled": True,
                    "provider": "mock",
                    "model": "mock-frontier",
                },
            }
        ),
        encoding="utf-8",
    )

    store = AuditStore(db_path=state_dir / "audit.sqlite", artifacts_dir=state_dir / "runs")
    seeded = build_demo_system_audit_report(
        target_repo="acme/cli-repo",
        audit_id="audit-cli-001",
    )
    store.save_system_audit(seeded)

    runner = CliRunner()

    # 1. `vibefab audit list --json`
    list_res = runner.invoke(cli_app, ["audit", "list", "--config", str(cfg_path), "--json"])
    assert list_res.exit_code == 0, list_res.output
    listed = json.loads(list_res.output)
    assert len(listed) == 1
    assert listed[0]["audit_id"] == "audit-cli-001"

    # 2. `vibefab audit show <audit_id> --json`
    show_res = runner.invoke(
        cli_app, ["audit", "show", "audit-cli-001", "--config", str(cfg_path), "--json"]
    )
    assert show_res.exit_code == 0, show_res.output
    shown = json.loads(show_res.output)
    assert shown["overall_grade"] == "C-"
    assert len(shown["findings"]) == 6

    # 3. `vibefab audit refine <audit_id> --severity critical,high --json`
    refine_res = runner.invoke(
        cli_app,
        [
            "audit",
            "refine",
            "audit-cli-001",
            "--config",
            str(cfg_path),
            "--severity",
            "critical,high",
            "--json",
        ],
    )
    assert refine_res.exit_code == 0, refine_res.output
    refined = json.loads(refine_res.output)
    assert refined["session_id"].startswith("refine-")
    assert refined["session"]["mode"] == "security"
    linked_findings = [
        f for f in refined["audit"]["findings"] if f["refinement_session_id"] == refined["session_id"]
    ]
    assert len(linked_findings) == 4  # 2 critical + 2 high

    # 4. Backward-compatible `vibefab audit --config ...` still works
    legacy_res = runner.invoke(cli_app, ["audit", "--config", str(cfg_path)])
    assert legacy_res.exit_code == 0, legacy_res.output
    assert "No factory runs recorded yet" in legacy_res.output


def test_config_system_audit_defaults_and_yaml_parsing() -> None:
    cfg = FactoryConfig(target_repo="owner/repo")
    assert cfg.system_audit.enabled is True
    assert cfg.system_audit.effort == "high"
    assert cfg.system_audit.timeout_seconds == 900
    assert cfg.system_audit.auto_trigger_every_n_merges == 0
    assert cfg.system_audit.auto_trigger_on_epic_complete is False
    assert cfg.system_audit.notify_on_critical_or_high is True

    claude_cfg = SystemAuditConfig(provider="claude")
    assert claude_cfg.model == "opus"

    # Also validate Scorecard grade normalization
    sc = ComponentScorecard(component="crates/core", grade="A-")
    assert sc.grade == "A-"
    finding = SystemAuditFinding(
        id="FIND-010",
        severity="critical",
        category="protocol_reality",
        component="crates/storage",
        title="Mock-echo 302 bug",
        description="Driver follows 302 redirects.",
    )
    assert finding.severity == "critical"
    assert finding.category == "protocol_reality"
