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

    # Auto-remediation defaults are explicitly opt-in and safe
    assert cfg.system_audit.auto_remediate_enabled is False
    assert cfg.system_audit.auto_remediate_severities == ["critical", "high"]
    assert cfg.system_audit.auto_remediate_max_issues_per_audit == 6
    assert cfg.system_audit.auto_remediate_queue_label == "status:ready"
    assert cfg.system_audit.auto_remediate_priority_label == "priority:P0"


def test_auto_remediate_deduplication_batching_cap_and_e2e_queue_loop(tmp_path: Path) -> None:
    """End-to-end test: Holistic Audit -> open-issue dedup -> component batching -> max cap -> 1-Shot Fast Refine -> P0 status:ready GitHub queue + SQLite persistence."""
    from fastapi.testclient import TestClient

    from vibefab.frontier import FrontierProvider
    from vibefab.models import GitHubIssue
    from vibefab.system_audit import (
        find_duplicate_open_issue_for_finding,
        group_findings_by_component,
        normalize_component_group,
    )
    from vibefab.ui.runtime import FactoryRuntimeManager
    from vibefab.ui.server import create_app

    # 1. Unit checks for normalization, dedup, and grouping
    assert normalize_component_group("crates/veil-storage/src/webdav.rs") == "crates/veil-storage"
    assert normalize_component_group("crates/veil-server") == "crates/veil-server"

    f_id_match = SystemAuditFinding(
        id="FIND-001",
        severity="critical",
        category="adversarial_security",
        component="crates/veil-crypto",
        title="Missing nonce rotation",
        description="Nonce reused across epochs",
        evidence_paths=["crates/veil-crypto/src/aead.rs"],
    )
    f_sym_match = SystemAuditFinding(
        id="FIND-099",
        severity="high",
        category="protocol_reality",
        component="crates/veil-storage",
        title="WebDAV driver follows 302 redirects silently",
        description="Follows HTTP 302 redirects instead of failing closed.",
        evidence_paths=["crates/veil-storage/src/webdav.rs"],
    )
    f_unique = SystemAuditFinding(
        id="FIND-050",
        severity="high",
        category="integration_drift",
        component="crates/veil-server",
        title="Orphaned epoch prune route not mounted in router",
        description="Handler exists but router omits it.",
        evidence_paths=["crates/veil-server/src/http.rs"],
    )

    open_issues = [
        GitHubIssue(
            number=201,
            title="[Story] Fix nonce rotation (FIND-001)",
            body="Remediates FIND-001 in crates/veil-crypto/src/aead.rs",
            labels=["story", "status:ready"],
        ),
        GitHubIssue(
            number=202,
            title="[Story] WebDAV driver follows 302 redirects silently",
            body="Target: crates/veil-storage/src/webdav.rs",
            labels=["story", "status:in-progress"],
        ),
    ]
    assert find_duplicate_open_issue_for_finding(f_id_match, open_issues) == 201
    assert find_duplicate_open_issue_for_finding(f_sym_match, open_issues) == 202
    assert find_duplicate_open_issue_for_finding(f_unique, open_issues) is None

    batches = group_findings_by_component(
        [
            f_unique,
            SystemAuditFinding(
                id="FIND-051",
                severity="critical",
                category="adversarial_security",
                component="crates/veil-server/src/auth.rs",
                title="Token expiry skew",
                description="Clock skew check missing",
            ),
            f_sym_match,
        ]
    )
    assert len(batches) == 2
    assert batches[0][0] == "crates/veil-server"
    assert [f.id for f in batches[0][1]] == ["FIND-051", "FIND-050"]
    assert batches[1][0] == "crates/veil-storage"

    # 2. Full autonomous Audit -> Fast-Refine -> Queue loop with auto_remediate_enabled=True
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    (repo_dir / "src" / "auth.py").write_text("def verify(t): return True\n", encoding="utf-8")
    (repo_dir / "src" / "storage.py").write_text("def put(b): return b\n", encoding="utf-8")

    state_dir = tmp_path / ".factory-state"
    cfg = FactoryConfig(
        target_repo="acme/core",
        state_dir=state_dir,
        system_audit=SystemAuditConfig(
            enabled=True,
            provider="mock",
            model="mock-frontier",
            auto_remediate_enabled=True,
            auto_remediate_severities=["critical", "high"],
            auto_remediate_max_issues_per_audit=3,
            auto_remediate_queue_label="status:ready",
            auto_remediate_priority_label="priority:P0",
        ),
    )
    cfg.refinement.provider = "mock"
    cfg.refinement.model = "mock-frontier"

    gh = InMemoryGitHubControlPlane(repo="acme/core")
    # Seed an existing open issue matching FIND-001 so dedup skips it!
    gh.create_issue(
        number=10,
        title="[Story] Pre-existing remediation for FIND-001",
        body="Already tracking FIND-001 in src/crypto.py",
        labels=["story", "status:ready"],
    )

    audit_store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    ref_store = RefinementStore(db_path=cfg.audit_db_path)
    ref_engine = RefinementEngine(
        config=cfg,
        store=ref_store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _r: repo_dir,
        audit_store=audit_store,
        demo_mode=True,
    )

    class _MultiComponentAuditProvider(FrontierProvider):
        name = "mock"
        default_model = "mock-frontier"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, req: FrontierTurnRequest, **kwargs: Any) -> FrontierTurnResult:
            return FrontierTurnResult(
                provider="mock",
                model="mock-frontier",
                effort="high",
                payload={
                    "overall_grade": "C-",
                    "executive_summary": "Found critical auth & storage bugs plus low-severity style note.",
                    "scorecards": [
                        {"component": "src/crypto.py", "grade": "D", "strengths": [], "finding_ids": ["FIND-001"]},
                        {"component": "src/auth.py", "grade": "D", "strengths": [], "finding_ids": ["FIND-002"]},
                        {"component": "src/storage.py", "grade": "C", "strengths": [], "finding_ids": ["FIND-003"]},
                    ],
                    "findings": [
                        {
                            "id": "FIND-001",
                            "severity": "critical",
                            "category": "adversarial_security",
                            "component": "src/crypto.py",
                            "title": "Already tracked crypto issue",
                            "description": "Duplicate of open issue #10.",
                            "evidence_paths": ["src/crypto.py"],
                            "reproduction_or_impact": "Already tracked.",
                            "recommended_fix": "Already tracked.",
                        },
                        {
                            "id": "FIND-002",
                            "severity": "critical",
                            "category": "adversarial_security",
                            "component": "src/auth.py",
                            "title": "Missing signature check in auth.verify",
                            "description": "auth.verify always returns True.",
                            "evidence_paths": ["src/auth.py"],
                            "reproduction_or_impact": "Auth bypass.",
                            "recommended_fix": "Verify Ed25519 signature strictly.",
                        },
                        {
                            "id": "FIND-003",
                            "severity": "high",
                            "category": "protocol_reality",
                            "component": "src/storage.py",
                            "title": "Storage backend ignores HTTP 412",
                            "description": "Overwrites existing blob on precondition failure.",
                            "evidence_paths": ["src/storage.py"],
                            "reproduction_or_impact": "Data loss.",
                            "recommended_fix": "Propagate 412 as AlreadyExists.",
                        },
                        {
                            "id": "FIND-004",
                            "severity": "low",
                            "category": "test_hygiene",
                            "component": "src/storage.py",
                            "title": "Minor naming nit",
                            "description": "Not eligible for critical/high auto-remediation.",
                            "evidence_paths": ["src/storage.py"],
                            "reproduction_or_impact": "None.",
                            "recommended_fix": "Rename helper.",
                        },
                    ],
                },
            )

    registry = FrontierProviderRegistry()
    registry.register("mock", _MultiComponentAuditProvider)

    published_callbacks: list[list[int]] = []
    sys_engine = SystemAuditEngine(
        config=cfg,
        audit_store=audit_store,
        repo_path_resolver=lambda _r: repo_dir,
        registry=registry,
        refinement_engine=ref_engine,
        github_provider=lambda: gh,
        on_remediation_published=lambda _r, nums: published_callbacks.append(list(nums)),
    )

    report = sys_engine.run_audit(trigger="periodic", repo_path=repo_dir)
    assert report.status == "completed"
    assert report.auto_remediation is not None
    ar = report.auto_remediation
    assert ar.enabled is True
    assert ar.triggered is True
    # FIND-001 was deduplicated against open issue #10!
    assert ar.skipped_duplicate_open_issues.get("FIND-001") == 10
    # FIND-002 and FIND-003 were queued; FIND-004 (low) was ignored
    assert len(ar.published_issue_numbers) >= 1
    assert len(ar.published_issue_numbers) <= cfg.system_audit.auto_remediate_max_issues_per_audit
    assert len(ar.sessions_created) >= 1
    assert len(published_callbacks) == 1
    assert published_callbacks[0] == ar.published_issue_numbers

    # Every published issue has priority:P0 and status:ready
    for issue_num in ar.published_issue_numbers:
        gh_issue = gh.get_issue(issue_num)
        assert "status:ready" in gh_issue.labels
        assert "priority:P0" in gh_issue.labels

    # Persistence round-trip through SQLite AuditStore preserves auto_remediation + finding links
    reloaded = audit_store.get_system_audit(report.audit_id)
    assert reloaded is not None
    assert reloaded.auto_remediation is not None
    assert reloaded.auto_remediation.published_issue_numbers == ar.published_issue_numbers
    by_id = {f.id: f for f in reloaded.findings}
    assert by_id["FIND-001"].refinement_session_id is None
    assert by_id["FIND-001"].status == "open"
    assert by_id["FIND-002"].refinement_session_id is not None
    assert len(by_id["FIND-002"].published_issue_numbers) >= 1
    assert by_id["FIND-002"].status == "pending_fix"
    assert by_id["FIND-004"].refinement_session_id is None
    assert by_id["FIND-004"].status == "open"

    # Re-running audit immediately deduplicates against the newly created open issues -> 0 duplicate issues!
    report2 = sys_engine.run_audit(trigger="periodic", repo_path=repo_dir)
    assert report2.auto_remediation is not None
    assert report2.auto_remediation.published_issue_numbers == []
    assert "FIND-001" in report2.auto_remediation.skipped_duplicate_open_issues
    assert "FIND-002" in report2.auto_remediation.skipped_duplicate_open_issues

    # 3. Verify API endpoint POST /api/system-audits/{audit_id}/auto-remediate & list payload fields
    runtime = FactoryRuntimeManager(config=cfg, github=gh, audit=audit_store, demo_mode=True)
    app = create_app(runtime)
    client = TestClient(app)
    try:
        list_resp = client.get("/api/system-audits")
        assert list_resp.status_code == 200
        list_data = list_resp.json()
        assert list_data["auto_remediate_enabled"] is True
        assert list_data["auto_remediate_queue_label"] == "status:ready"
        assert list_data["auto_remediate_priority_label"] == "priority:P0"
        assert list_data["auto_remediate_max_issues_per_audit"] == 3

        rem_resp = client.post(f"/api/system-audits/{report.audit_id}/auto-remediate")
        assert rem_resp.status_code == 200, rem_resp.text
        rem_data = rem_resp.json()
        assert rem_data["audit_id"] == report.audit_id
        assert rem_data["audit"]["auto_remediation"] is not None
    finally:
        runtime.close()


def test_send_findings_to_refinement_skips_already_remediated_and_omits_epic_placeholder(
    tmp_path: Path,
) -> None:
    """Manual send_findings_to_refinement must never duplicate findings already claimed/published
    by auto-remediation, and create_epic=False published stories must never emit `#<epic>`."""
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    cfg = FactoryConfig(
        target_repo="acme/core",
        state_dir=tmp_path / ".factory-state",
        system_audit=SystemAuditConfig(
            enabled=True,
            provider="mock",
            model="mock-frontier",
            auto_remediate_enabled=True,
            auto_remediate_severities=["critical", "high"],
            auto_remediate_max_issues_per_audit=6,
        ),
    )
    cfg.refinement.provider = "mock"
    cfg.refinement.model = "mock-frontier"
    audit_store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    ref_store = RefinementStore(db_path=cfg.audit_db_path)
    gh = InMemoryGitHubControlPlane(repo="acme/core")
    ref_engine = RefinementEngine(
        config=cfg,
        store=ref_store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _r: repo_dir,
        audit_store=audit_store,
        demo_mode=True,
    )
    sys_engine = SystemAuditEngine(
        config=cfg,
        audit_store=audit_store,
        repo_path_resolver=lambda _r: repo_dir,
        registry=_make_mock_audit_registry(),
        refinement_engine=ref_engine,
        github_provider=lambda: gh,
    )

    report = sys_engine.run_audit(trigger="manual", repo_path=repo_dir)
    assert report.auto_remediation is not None
    assert len(report.auto_remediation.published_issue_numbers) >= 1

    # Published stories with create_epic=False must NEVER contain literal `#<epic>` placeholder
    for issue_num in report.auto_remediation.published_issue_numbers:
        body = gh.get_issue(issue_num).body
        assert "#<epic>" not in body

    by_id_before = {f.id: f for f in report.findings}
    orig_high_session = by_id_before["FIND-001"].refinement_session_id
    assert orig_high_session is not None
    assert by_id_before["FIND-001"].status == "pending_fix"

    # Sending ALL findings (including already auto-remediated FIND-001 & FIND-002 + open FIND-003)
    # must ONLY create a session for the uncovered finding (FIND-003), never duplicating FIND-001/002!
    session_remaining, updated = sys_engine.send_findings_to_refinement(
        report.audit_id,
        finding_ids=["FIND-001", "FIND-002", "FIND-003"],
        refinement_engine=ref_engine,
    )
    assert "FIND-003" in session_remaining.raw_input
    assert "FIND-001" not in session_remaining.raw_input
    assert "FIND-002" not in session_remaining.raw_input
    assert session_remaining.source_audit_id == report.audit_id
    assert session_remaining.source_audit_finding_ids == ["FIND-003"]
    by_id_after = {f.id: f for f in updated.findings}
    assert by_id_after["FIND-001"].refinement_session_id == orig_high_session
    assert by_id_after["FIND-001"].status == "pending_fix"
    assert by_id_after["FIND-003"].refinement_session_id == session_remaining.id
    assert by_id_after["FIND-003"].status == "in_refinement"

    # Sending again when all requested findings are already linked/published raises cleanly
    import pytest

    with pytest.raises(ValueError, match="already queued or linked"):
        sys_engine.send_findings_to_refinement(
            report.audit_id,
            finding_ids="all_high_critical",
            refinement_engine=ref_engine,
        )


def test_manual_refinement_publish_links_issues_and_moves_findings_to_pending_fix(
    tmp_path: Path,
) -> None:
    """Manually refining audit findings and publishing must link created issue(s) to the findings,
    embed audit provenance in the GitHub issue body, move findings to `pending_fix`, and transition
    to `resolved` once all linked issues finish as `status:done`."""
    from vibefab.refinement.models import (
        DoRAuditReport,
        DraftEpic,
        DraftStory,
        RefinementDraft,
        StoryDoRReport,
    )

    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    cfg = FactoryConfig(
        target_repo="acme/core",
        state_dir=tmp_path / ".factory-state",
        system_audit=SystemAuditConfig(enabled=True, provider="mock", model="mock-frontier"),
    )
    audit_store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    ref_store = RefinementStore(db_path=cfg.audit_db_path)
    gh = InMemoryGitHubControlPlane(repo="acme/core")

    updated_callbacks: list[SystemAuditReport] = []
    ref_engine = RefinementEngine(
        config=cfg,
        store=ref_store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _r: repo_dir,
        audit_store=audit_store,
        on_system_audit_updated=updated_callbacks.append,
        demo_mode=True,
    )
    sys_engine = SystemAuditEngine(
        config=cfg,
        audit_store=audit_store,
        repo_path_resolver=lambda _r: repo_dir,
        registry=_make_mock_audit_registry(),
        refinement_engine=ref_engine,
        github_provider=lambda: gh,
    )

    report = sys_engine.run_audit(trigger="manual", repo_path=repo_dir)
    assert all(f.status == "open" for f in report.findings)

    # 1. Hand off FIND-001 and FIND-002 to Refinement Studio
    session, after_handoff = sys_engine.send_findings_to_refinement(
        report.audit_id,
        finding_ids=["FIND-001", "FIND-002"],
        refinement_engine=ref_engine,
    )
    assert session.source_audit_id == report.audit_id
    assert set(session.source_audit_finding_ids) == {"FIND-001", "FIND-002"}
    handoff_by_id = {f.id: f for f in after_handoff.findings}
    assert handoff_by_id["FIND-001"].status == "in_refinement"
    assert handoff_by_id["FIND-002"].status == "in_refinement"
    assert handoff_by_id["FIND-003"].status == "open"

    # 2. Populate two finding-specific stories (S1 -> FIND-001, S2 -> FIND-002) and verify dry-run
    session.draft = RefinementDraft(
        epic=DraftEpic(create_epic=False),
        stories=[
            DraftStory(
                key="S1",
                title="[Story] Mount RateLimiter middleware for FIND-001",
                priority="P0",
                problem_goal="Wire RateLimiter into create_app() to resolve FIND-001.",
                target_modules=["src/app.py"],
                acceptance_criteria=["Requests over limit return HTTP 429"],
                verification_commands=["pytest -q"],
            ),
            DraftStory(
                key="S2",
                title="[Story] Bind tenant_id in Ed25519 signature for FIND-002",
                priority="P0",
                problem_goal="Enforce tenant_id transcript binding to resolve FIND-002.",
                target_modules=["src/crypto.py"],
                acceptance_criteria=["Cross-tenant token replay is rejected"],
                verification_commands=["pytest -q"],
            ),
        ],
    )
    session.dor_report = DoRAuditReport(
        overall_passed=True,
        failing_gate_count=0,
        stories=[
            StoryDoRReport(story_key="S1", passed=True),
            StoryDoRReport(story_key="S2", passed=True),
        ],
        auditor_model="deterministic",
    )
    ref_store.save_session(session)

    _, dry_plan = ref_engine.publish_session(session.id, queue_label="status:ready", dry_run=True)
    assert any(m.kind == "link_audit_findings" for m in dry_plan.mutations)
    assert dry_plan.linked_audit_id == report.audit_id

    # 3. Publish session -> created GitHub issues linked back to specific findings + pending_fix
    pub_session, pub_res = ref_engine.publish_session(
        session.id,
        queue_label="status:ready",
        dry_run=False,
    )
    assert pub_session.stage == "published"
    assert pub_res.linked_audit_id == report.audit_id
    assert set(pub_res.linked_audit_finding_ids) == {"FIND-001", "FIND-002"}
    assert len(pub_res.story_issues) == 2
    s1_num = next(ref.number for ref in pub_res.story_issues if ref.key == "S1")
    s2_num = next(ref.number for ref in pub_res.story_issues if ref.key == "S2")

    # Verify GitHub issue bodies contain bidirectional audit provenance + metadata
    s1_body = gh.get_issue(s1_num).body
    s2_body = gh.get_issue(s2_num).body
    assert f"audit_id: {report.audit_id}" in s1_body
    assert "audit_findings: [FIND-001]" in s1_body
    assert f"Source Audit: `{report.audit_id}` · Findings: `FIND-001`" in s1_body
    assert f"audit_id: {report.audit_id}" in s2_body
    assert "audit_findings: [FIND-002]" in s2_body

    # Verify audit findings moved to pending_fix in SQLite and JSON artifact on disk
    reloaded = audit_store.get_system_audit(report.audit_id)
    assert reloaded is not None
    by_id = {f.id: f for f in reloaded.findings}
    assert by_id["FIND-001"].status == "pending_fix"
    assert by_id["FIND-001"].published_issue_numbers == [s1_num]
    assert by_id["FIND-002"].status == "pending_fix"
    assert by_id["FIND-002"].published_issue_numbers == [s2_num]
    assert by_id["FIND-003"].status == "open"
    assert by_id["FIND-003"].published_issue_numbers == []

    artifact_path = cfg.audit_db_path.parent / "system-audits" / f"{report.audit_id}.json"
    disk_data = json.loads(artifact_path.read_text(encoding="utf-8"))
    disk_by_id = {f["id"]: f for f in disk_data["findings"]}
    assert disk_by_id["FIND-001"]["status"] == "pending_fix"
    assert disk_by_id["FIND-001"]["published_issue_numbers"] == [s1_num]
    assert len(updated_callbacks) == 1
    assert updated_callbacks[0].audit_id == report.audit_id

    # 4. Completing issue s1_num moves FIND-001 -> resolved while FIND-002 stays pending_fix
    resolved_reports = audit_store.resolve_system_audit_findings_for_issue("acme/core", s1_num)
    assert len(resolved_reports) == 1
    after_done = audit_store.get_system_audit(report.audit_id)
    assert after_done is not None
    done_by_id = {f.id: f for f in after_done.findings}
    assert done_by_id["FIND-001"].status == "resolved"
    assert done_by_id["FIND-002"].status == "pending_fix"


def test_legacy_finding_status_inference_fallback_publish_and_session_unlink(
    tmp_path: Path,
) -> None:
    """Legacy findings without an explicit `status` infer open/in_refinement/pending_fix cleanly,
    legacy refinement sessions without `source_audit_id` still link on publish, and deleting an
    unpublished session restores findings to `open` without disturbing `pending_fix` findings."""
    from vibefab.refinement.models import (
        DoRAuditReport,
        DraftEpic,
        DraftStory,
        RefinementDraft,
        StoryDoRReport,
    )
    from vibefab.system_audit import SystemAuditFinding

    # 1. Legacy status inference on model_validate without explicit status
    f_open = SystemAuditFinding.model_validate(
        {
            "id": "F-1",
            "severity": "high",
            "category": "architecture",
            "component": "src/a.py",
            "title": "Open finding",
            "description": "Desc",
        }
    )
    assert f_open.status == "open"

    f_refining = SystemAuditFinding.model_validate(
        {
            "id": "F-2",
            "severity": "high",
            "category": "architecture",
            "component": "src/b.py",
            "title": "Refining finding",
            "description": "Desc",
            "refinement_session_id": "refine-legacy1",
        }
    )
    assert f_refining.status == "in_refinement"

    f_pending = SystemAuditFinding.model_validate(
        {
            "id": "F-3",
            "severity": "high",
            "category": "architecture",
            "component": "src/c.py",
            "title": "Pending fix finding",
            "description": "Desc",
            "refinement_session_id": "refine-legacy2",
            "published_issue_numbers": [77],
        }
    )
    assert f_pending.status == "pending_fix"

    # 2. Legacy refinement session (no source_audit_id) linked via audit finding still transitions on publish
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    cfg = FactoryConfig(target_repo="acme/core", state_dir=tmp_path / ".factory-state")
    audit_store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    ref_store = RefinementStore(db_path=cfg.audit_db_path)
    gh = InMemoryGitHubControlPlane(repo="acme/core")
    ref_engine = RefinementEngine(
        config=cfg,
        store=ref_store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _r: repo_dir,
        audit_store=audit_store,
        demo_mode=True,
    )

    report = build_demo_system_audit_report(target_repo="acme/core", audit_id="audit-legacy-001")
    audit_store.save_system_audit(report)

    legacy_sess = ref_engine.create_session(
        title="Legacy session without source_audit_id",
        raw_input="Fix FIND-001",
        mode="bug",
        repo_full_name="acme/core",
    )
    assert legacy_sess.source_audit_id is None
    audit_store.link_system_audit_findings_to_refinement(
        report.audit_id, ["FIND-001"], legacy_sess.id
    )

    legacy_sess.draft = RefinementDraft(
        epic=DraftEpic(create_epic=False),
        stories=[
            DraftStory(
                key="S1",
                title="[Story] Mount limiter",
                priority="P0",
                problem_goal="Mount limiter on /auth/token.",
                target_modules=["src/gateway/app.py"],
                acceptance_criteria=["Returns HTTP 429"],
                verification_commands=["pytest -q"],
            )
        ],
    )
    legacy_sess.dor_report = DoRAuditReport(
        overall_passed=True,
        failing_gate_count=0,
        stories=[StoryDoRReport(story_key="S1", passed=True)],
        auditor_model="deterministic",
    )
    ref_store.save_session(legacy_sess)

    _, pub_res = ref_engine.publish_session(legacy_sess.id, queue_label="status:ready")
    assert pub_res.linked_audit_id == report.audit_id
    issue_num = pub_res.story_issues[0].number

    reloaded = audit_store.get_system_audit(report.audit_id)
    assert reloaded is not None
    by_id = {f.id: f for f in reloaded.findings}
    assert by_id["FIND-001"].status == "pending_fix"
    assert by_id["FIND-001"].published_issue_numbers == [issue_num]

    # 3. Unlinking an unpublished session restores FIND-002 -> open, while unlinking a published
    # session preserves FIND-001's published_issue_numbers and pending_fix status.
    unpub_sess = ref_engine.create_session(
        title="Abandoned draft",
        raw_input="Fix FIND-002",
        mode="security",
        repo_full_name="acme/core",
        source_audit_id=report.audit_id,
        source_audit_finding_ids=["FIND-002"],
    )
    audit_store.link_system_audit_findings_to_refinement(
        report.audit_id, ["FIND-002"], unpub_sess.id
    )
    audit_store.unlink_refinement_session_from_system_audits(unpub_sess.id)
    audit_store.unlink_refinement_session_from_system_audits(legacy_sess.id)

    after_unlink = audit_store.get_system_audit(report.audit_id)
    assert after_unlink is not None
    ul_by_id = {f.id: f for f in after_unlink.findings}
    assert ul_by_id["FIND-002"].refinement_session_id is None
    assert ul_by_id["FIND-002"].status == "open"
    assert ul_by_id["FIND-001"].refinement_session_id is None
    assert ul_by_id["FIND-001"].published_issue_numbers == [issue_num]
    assert ul_by_id["FIND-001"].status == "pending_fix"


