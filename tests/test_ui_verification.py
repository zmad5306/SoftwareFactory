"""Unit tests for headless UI verification (Playwright web & Xvfb desktop) and prompt propagation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response

from software_factory.audit import AuditStore
from software_factory.config import (
    FactoryConfig,
    ResolvedSandboxConfig,
    TargetRepoCommands,
    TargetRepoConfig,
    UIVerificationConfig,
    UIViewport,
)
from software_factory.graph import render_pr_description
from software_factory.models import (
    ArchitectOutput,
    CommandEvidence,
    GitHubIssue,
    ProductOwnerOutput,
    RoleName,
    SpecialistReviewBundle,
    UIVerificationReport,
    UIVerificationScreenshot,
)
from software_factory.roles.runner import (
    run_internal_uat,
    run_qa_tester,
    run_specialist_reviewer,
)
from software_factory.safety import CostBudgetTracker
from software_factory.ui_verification import (
    format_ui_verification_summary,
    is_ui_or_desktop_path,
    run_ui_verification,
    should_run_ui_verification,
)
from software_factory.workspace.base import WorkspaceHandle

# Minimal valid 1x1 PNG bytes for screenshot artifact tests.
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


class FakeUIWorkspace:
    """In-memory WorkspaceRunner stub simulating web/desktop UI verification commands."""

    def __init__(
        self,
        *,
        changed_files: list[str] | None = None,
        is_containerized: bool = False,
        on_run_command: Any = None,
    ) -> None:
        self._changed_files = changed_files or []
        self.is_containerized = is_containerized
        self._on_run_command = on_run_command
        self.commands_run: list[tuple[str, str, dict[str, Any]]] = []

    def run_command(
        self,
        handle: WorkspaceHandle,
        command: str,
        name: str = "shell",
        timeout_seconds: int = 120,
        **kwargs: Any,
    ) -> CommandEvidence:
        self.commands_run.append((name, command, kwargs))
        if self._on_run_command is not None:
            return self._on_run_command(handle, command, name, kwargs)
        return CommandEvidence(name=name, command=command, exit_code=0, stdout="ok")

    def get_diff(self, handle: WorkspaceHandle, against_base: bool = True) -> str:
        return "diff --git a/ui/App.tsx b/ui/App.tsx\n+<div>hello</div>"

    def get_changed_files(self, handle: WorkspaceHandle) -> list[str]:
        return list(self._changed_files)

    def get_status(self, handle: WorkspaceHandle) -> str:
        return " M ui/App.tsx"

    def get_recent_commits(self, handle: WorkspaceHandle, limit: int = 10) -> str:
        return "abc1234 feat"

    def find_unresolved_conflicts(self, handle: WorkspaceHandle) -> list[str]:
        return []


def test_should_run_ui_verification_triggers() -> None:
    disabled = UIVerificationConfig(enabled=False)
    assert should_run_ui_verification(disabled, ["ui/App.tsx"])[0] is False

    ui_only = UIVerificationConfig(enabled=True, trigger="ui_changes")
    assert should_run_ui_verification(ui_only, ["src/api/server.py"])[0] is False
    assert should_run_ui_verification(ui_only, ["ui/src/Button.tsx"])[0] is True
    assert should_run_ui_verification(ui_only, ["crates/veil-desktop/src/main.rs"])[0] is True
    assert should_run_ui_verification(ui_only, ["src/backend.py"], risk_surfaces=["ui"])[0] is True

    always = UIVerificationConfig(enabled=True, trigger="always")
    assert should_run_ui_verification(always, ["src/backend.py"])[0] is True
    assert is_ui_or_desktop_path("crates/veil-desktop/tauri.conf.json") is True
    assert is_ui_or_desktop_path("crates/veil-crypto/src/lib.rs") is False


def test_web_ui_verification_pass_persists_report_and_screenshots(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    handle = WorkspaceHandle(
        issue_number=11,
        worktree_path=wt,
        branch_name="factory/issue-11",
        base_branch="main",
        sandbox_backend="docker",
    )
    audit = AuditStore(db_path=tmp_path / "audit.sqlite", artifacts_dir=tmp_path / "runs")

    def simulate_probe(h: WorkspaceHandle, cmd: str, name: str, _kw: dict[str, Any]) -> CommandEvidence:
        art = h.worktree_path / ".factory-ui-artifacts"
        assert (art / "_sf_playwright_probe.mjs").is_file()
        assert (art / "_sf_runner.sh").is_file()
        (art / "root_desktop.png").write_bytes(_TINY_PNG)
        (art / "probe_report.json").write_text(
            json.dumps(
                {
                    "ok": True,
                    "fatal_error": "",
                    "routes": [
                        {
                            "route": "/",
                            "url": "http://127.0.0.1:4173/",
                            "viewport": "desktop",
                            "width": 1280,
                            "height": 800,
                            "http_status": 200,
                            "title": "Demo App",
                            "console_errors": [],
                            "page_errors": [],
                            "broken_images": [],
                            "has_horizontal_overflow": False,
                            "screenshot": "root_desktop.png",
                            "passed": True,
                            "error": "",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return CommandEvidence(name=name, command=cmd, exit_code=0, stdout="probe ok")

    ws = FakeUIWorkspace(changed_files=["ui/src/App.tsx"], on_run_command=simulate_probe)
    sandbox = ResolvedSandboxConfig(
        backend="docker",
        image="mcr.microsoft.com/playwright:v1.49.0-noble",
        ui_verification=UIVerificationConfig(
            enabled=True,
            mode="web",
            start_command="npm run preview",
            url="http://127.0.0.1:4173",
            routes=["/"],
            viewports=[UIViewport(name="desktop", width=1280, height=800)],
        ),
    )

    report = run_ui_verification(
        workspace=ws,  # type: ignore[arg-type]
        handle=handle,
        sandbox_config=sandbox,
        changed_files=["ui/src/App.tsx"],
        audit=audit,
        run_id="run-web-1",
    )
    assert report is not None
    assert report.executed is True
    assert report.passed is True
    assert len(report.routes_checked) == 1
    assert report.routes_checked[0].http_status == 200
    assert len(report.screenshots) == 1
    assert report.screenshots[0].filename == "root_desktop.png"

    # Temporary artifacts inside worktree must be cleaned up so git stays spotless
    assert not (wt / ".factory-ui-artifacts").exists()

    # Persisted cleanly in AuditStore
    assert audit.has_ui_verification_artifact("run-web-1") is True
    stored = audit.get_ui_verification_artifact("run-web-1")
    assert stored is not None and stored["passed"] is True
    shot_path = audit.get_ui_screenshot_path("run-web-1", "root_desktop.png")
    assert shot_path is not None and shot_path.read_bytes() == _TINY_PNG


def test_web_ui_verification_console_and_page_error_gating(tmp_path: Path) -> None:
    wt = tmp_path / "wt-err"
    wt.mkdir()
    handle = WorkspaceHandle(
        issue_number=12,
        worktree_path=wt,
        branch_name="factory/issue-12",
        base_branch="main",
    )

    def simulate_errors(h: WorkspaceHandle, cmd: str, name: str, _kw: dict[str, Any]) -> CommandEvidence:
        art = h.worktree_path / ".factory-ui-artifacts"
        (art / "probe_report.json").write_text(
            json.dumps(
                {
                    "ok": False,
                    "fatal_error": "",
                    "routes": [
                        {
                            "route": "/",
                            "url": "http://127.0.0.1:4173/",
                            "viewport": "desktop",
                            "width": 1280,
                            "height": 800,
                            "http_status": 200,
                            "title": "Broken",
                            "console_errors": ["TypeError: undefined is not a function"],
                            "page_errors": ["Uncaught ReferenceError: foo is not defined"],
                            "broken_images": [],
                            "has_horizontal_overflow": True,
                            "screenshot": None,
                            "passed": False,
                            "error": "",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return CommandEvidence(name=name, command=cmd, exit_code=1, stderr="probe failed")

    ws = FakeUIWorkspace(changed_files=["ui/App.tsx"], on_run_command=simulate_errors)
    sandbox = ResolvedSandboxConfig(
        backend="docker",
        ui_verification=UIVerificationConfig(
            enabled=True,
            mode="web",
            url="http://127.0.0.1:4173",
            fail_on_console_error=True,
            fail_on_page_error=True,
        ),
    )

    report = run_ui_verification(
        workspace=ws,  # type: ignore[arg-type]
        handle=handle,
        sandbox_config=sandbox,
        changed_files=["ui/App.tsx"],
    )
    assert report is not None
    assert report.passed is False
    assert len(report.console_errors) == 1
    assert len(report.page_errors) == 1
    assert any("console.error" in f for f in report.failures)
    assert any("pageerror" in f for f in report.failures)


def test_desktop_ui_verification_xvfb_and_artifacts(tmp_path: Path) -> None:
    wt = tmp_path / "wt-desk"
    wt.mkdir()
    handle = WorkspaceHandle(
        issue_number=15,
        worktree_path=wt,
        branch_name="factory/issue-15",
        base_branch="main",
        sandbox_backend="docker",
    )
    audit = AuditStore(db_path=tmp_path / "audit.sqlite", artifacts_dir=tmp_path / "runs")

    def simulate_desktop(h: WorkspaceHandle, cmd: str, name: str, kw: dict[str, Any]) -> CommandEvidence:
        assert kw.get("wrap_xvfb") is True
        art = h.worktree_path / ".factory-ui-artifacts"
        (art / "veil-desktop-xvfb.png").write_bytes(_TINY_PNG)
        (art / "desktop_verification.json").write_text(
            json.dumps({"passed": True, "console_errors": [], "page_errors": []}),
            encoding="utf-8",
        )
        return CommandEvidence(name=name, command=cmd, exit_code=0, stdout="veil-desktop 0.1.0")

    ws = FakeUIWorkspace(
        changed_files=["crates/veil-desktop/src/main.rs"],
        is_containerized=True,
        on_run_command=simulate_desktop,
    )
    sandbox = ResolvedSandboxConfig(
        backend="docker",
        xvfb=True,
        ui_verification=UIVerificationConfig(
            enabled=True,
            mode="desktop",
            test_command="bash scripts/verify-ui-sandbox.sh",
            capture_screenshots=True,
        ),
    )

    report = run_ui_verification(
        workspace=ws,  # type: ignore[arg-type]
        handle=handle,
        sandbox_config=sandbox,
        changed_files=["crates/veil-desktop/src/main.rs"],
        audit=audit,
        run_id="run-desk-1",
    )
    assert report is not None
    assert report.mode == "desktop"
    assert report.passed is True
    assert [s.filename for s in report.screenshots] == ["veil-desktop-xvfb.png"]
    assert not (wt / ".factory-ui-artifacts").exists()
    assert audit.get_ui_screenshot_path("run-desk-1", "veil-desktop-xvfb.png") is not None


def test_ui_verification_propagates_to_test_ux_review_accept_and_pr(tmp_path: Path) -> None:
    wt = tmp_path / "wt-prop"
    wt.mkdir()
    handle = WorkspaceHandle(
        issue_number=21,
        worktree_path=wt,
        branch_name="factory/issue-21",
        base_branch="main",
        sandbox_backend="docker",
    )
    audit = AuditStore(db_path=tmp_path / "audit.sqlite", artifacts_dir=tmp_path / "runs")
    cfg = FactoryConfig(target_repo="owner/web-app", state_dir=tmp_path / "state")
    target = TargetRepoConfig(
        stack="node",
        commands=TargetRepoCommands(test="npm test"),
    )
    issue = GitHubIssue(number=21, title="Polish navbar", body="## Acceptance Criteria\n- [ ] Navbar renders cleanly")
    po = ProductOwnerOutput(decision="proceed", summary="Navbar polish", acceptance_criteria=["Navbar renders cleanly"])
    arch = ArchitectOutput(decision="proceed", plan_summary="Update Navbar.tsx", files_to_modify=["ui/Navbar.tsx"], risk_surfaces=["ui"])

    captured_prompts: dict[RoleName, str] = {}

    def gateway_handler(role: RoleName, messages: list[dict[str, Any]], _idx: int) -> Any:
        captured_prompts[role] = messages[-1]["content"]
        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "All tests + UI checks passed"})
        if role == RoleName.UX_UI_REVIEW:
            return json_response({"decision": "approve", "summary": "UI looks great"})
        if role == RoleName.ACCEPT:
            return json_response(
                {
                    "decision": "accept",
                    "summary": "Accepted with UI verification",
                    "criteria_results": [{"criterion": "Navbar renders cleanly", "passed": True, "evidence": "Playwright HTTP 200"}],
                }
            )
        raise AssertionError(f"Unexpected role {role}")

    gateway = ScriptedGateway(gateway_handler)

    def sim_ws(h: WorkspaceHandle, cmd: str, name: str, _kw: dict[str, Any]) -> CommandEvidence:
        if name == "ui_verification":
            art = h.worktree_path / ".factory-ui-artifacts"
            (art / "home_desktop.png").write_bytes(_TINY_PNG)
            (art / "probe_report.json").write_text(
                json.dumps(
                    {
                        "ok": True,
                        "fatal_error": "",
                        "routes": [
                            {
                                "route": "/",
                                "url": "http://127.0.0.1:4173/",
                                "viewport": "desktop",
                                "width": 1280,
                                "height": 800,
                                "http_status": 200,
                                "title": "Web App",
                                "console_errors": [],
                                "page_errors": [],
                                "broken_images": [],
                                "has_horizontal_overflow": False,
                                "screenshot": "home_desktop.png",
                                "passed": True,
                                "error": "",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
        return CommandEvidence(name=name, command=cmd, exit_code=0, stdout="ok")

    ws = FakeUIWorkspace(changed_files=["ui/Navbar.tsx"], on_run_command=sim_ws)
    sandbox = ResolvedSandboxConfig(
        backend="docker",
        ui_verification=UIVerificationConfig(
            enabled=True,
            mode="web",
            url="http://127.0.0.1:4173",
            routes=["/"],
            viewports=[UIViewport(name="desktop", width=1280, height=800)],
        ),
    )
    budget = CostBudgetTracker(cfg.guardrails)

    qa_out, _, _ = run_qa_tester(
        gateway=gateway,
        config=cfg,
        workspace=ws,  # type: ignore[arg-type]
        handle=handle,
        target_config=target,
        issue=issue,
        po_output=po,
        budget=budget,
        sandbox_config=sandbox,
        architect_output=arch,
        audit=audit,
        run_id="run-prop-21",
    )
    assert qa_out.decision == "pass"
    assert qa_out.ui_verification is not None and qa_out.ui_verification.passed is True
    assert "Headless UI Verification Results" in captured_prompts[RoleName.TEST]
    assert "home_desktop.png" in captured_prompts[RoleName.TEST]

    ux_out, _, _ = run_specialist_reviewer(
        role=RoleName.UX_UI_REVIEW,
        gateway=gateway,
        config=cfg,
        workspace=ws,  # type: ignore[arg-type]
        handle=handle,
        issue=issue,
        po_output=po,
        architect_output=arch,
        budget=budget,
        ui_verification=qa_out.ui_verification,
    )
    assert ux_out.decision == "approve"
    assert "Headless UI Verification Runtime Evidence" in captured_prompts[RoleName.UX_UI_REVIEW]
    assert "HTTP 200" in captured_prompts[RoleName.UX_UI_REVIEW]

    uat_out, _, _ = run_internal_uat(
        gateway=gateway,
        config=cfg,
        workspace=ws,  # type: ignore[arg-type]
        handle=handle,
        issue=issue,
        po_output=po,
        review_bundle=SpecialistReviewBundle(decision="approve", reviews={"ux_ui_review": ux_out}),
        qa_output=qa_out,
        existing_pr=None,
        budget=budget,
    )
    assert uat_out.decision == "accept"
    assert "Headless UI Verification Summary" in captured_prompts[RoleName.ACCEPT]

    pr_body = render_pr_description(
        issue=issue,
        architect=arch,
        developer=None,
        review_bundle=SpecialistReviewBundle(decision="approve", reviews={"ux_ui_review": ux_out}),
        qa=qa_out,
        uat=uat_out,
        rework_cycles=0,
        conflicts_auto_resolved=False,
    )
    assert "### Headless UI Verification" in pr_body
    assert "home_desktop.png" in pr_body


def test_qa_tester_short_circuits_on_ui_verification_failure(tmp_path: Path) -> None:
    wt = tmp_path / "wt-fail"
    wt.mkdir()
    handle = WorkspaceHandle(
        issue_number=22,
        worktree_path=wt,
        branch_name="factory/issue-22",
        base_branch="main",
    )
    cfg = FactoryConfig(target_repo="owner/app", state_dir=tmp_path / "state")
    target = TargetRepoConfig(stack="node", commands=TargetRepoCommands(test="npm test"))

    def fail_ui(h: WorkspaceHandle, cmd: str, name: str, _kw: dict[str, Any]) -> CommandEvidence:
        if name == "ui_verification":
            return CommandEvidence(name=name, command=cmd, exit_code=1, stderr="UI_SERVER_NOT_READY")
        return CommandEvidence(name=name, command=cmd, exit_code=0, stdout="tests passed")

    def fail_if_llm_called(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("LLM should not be called when UI verification fails")

    ws = FakeUIWorkspace(changed_files=["ui/App.tsx"], on_run_command=fail_ui)
    sandbox = ResolvedSandboxConfig(
        backend="docker",
        ui_verification=UIVerificationConfig(enabled=True, mode="web", url="http://127.0.0.1:4173"),
    )

    qa_out, transcript, _ = run_qa_tester(
        gateway=ScriptedGateway(fail_if_llm_called),
        config=cfg,
        workspace=ws,  # type: ignore[arg-type]
        handle=handle,
        target_config=target,
        issue=GitHubIssue(number=22, title="Broken UI"),
        po_output=None,
        budget=CostBudgetTracker(cfg.guardrails),
        sandbox_config=sandbox,
    )
    assert qa_out.decision == "fail"
    assert transcript == []
    assert qa_out.ui_verification is not None and qa_out.ui_verification.passed is False
    assert "UI_SERVER_NOT_READY" in format_ui_verification_summary(qa_out.ui_verification)

    # Confirm UIVerificationReport helper renders skipped cleanly
    skipped = UIVerificationReport(
        enabled=True,
        executed=False,
        skipped_reason="No UI files changed",
        screenshots=[UIVerificationScreenshot(filename="a.png")],
    )
    assert "SKIPPED" in format_ui_verification_summary(skipped)
