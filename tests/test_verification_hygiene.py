"""Unit tests for fail-closed verification hygiene, slow-test parsing, and skill rules."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from vibefab.audit import AuditStore
from vibefab.config import (
    FactoryConfig,
    GuardrailsConfig,
    TargetRepoCommands,
    TargetRepoConfig,
    resolve_verification_hygiene,
)
from vibefab.graph import render_pr_description
from vibefab.models import (
    ArchitectOutput,
    CodeReviewOutput,
    CommandEvidence,
    GitHubIssue,
    ParsedIssueMetadata,
    PullRequestInfo,
    QATestOutput,
    RoleName,
    RunSummary,
    StatusLabel,
    TokenUsage,
)
from vibefab.roles.runner import (
    _run_deterministic_checks,
    run_qa_tester,
    run_specialist_reviewer,
)
from vibefab.safety import CostBudgetTracker
from vibefab.uat.skill import build_uat_prompt
from vibefab.ui.runtime import FactoryRuntimeManager
from vibefab.verification_hygiene import (
    analyze_command_hygiene,
    apply_verification_hygiene,
    detect_silent_skips,
    format_hygiene_warnings_block,
    parse_slow_tests,
)
from vibefab.workspace.base import WorkspaceHandle


def test_verification_hygiene_config_resolution_and_validation() -> None:
    guardrails = GuardrailsConfig()
    assert guardrails.max_single_test_seconds == 15.0
    assert guardrails.strict_verification_hygiene is False
    assert len(guardrails.fail_on_silent_skip_patterns) >= 4

    # Repo overrides (both top-level and nested `verification_hygiene` block)
    repo_top = TargetRepoConfig(
        max_single_test_seconds=8.0,
        strict_verification_hygiene=True,
        fail_on_silent_skip_patterns=[r"tool missing"],
    )
    resolved = resolve_verification_hygiene(guardrails, repo_top)
    assert resolved.max_single_test_seconds == 8.0
    assert resolved.strict_verification_hygiene is True
    assert resolved.fail_on_silent_skip_patterns == [r"tool missing"]

    repo_nested = TargetRepoConfig.model_validate(
        {
            "stack": "rust",
            "verification_hygiene": {
                "max_single_test_seconds": 12.5,
                "strict_verification_hygiene": True,
            },
        }
    )
    resolved_nested = resolve_verification_hygiene(guardrails, repo_nested)
    assert resolved_nested.max_single_test_seconds == 12.5
    assert resolved_nested.strict_verification_hygiene is True

    # Invalid regex rejected fail-closed
    with pytest.raises(ValueError, match="Invalid silent-skip regex"):
        GuardrailsConfig(fail_on_silent_skip_patterns=["[unterminated"])


def test_silent_skip_detector_catches_missing_tools_and_ignores_benign_skips() -> None:
    patterns = GuardrailsConfig().fail_on_silent_skip_patterns

    ev_valgrind = CommandEvidence(
        name="test",
        command="bash scripts/verify-zeroize.sh",
        exit_code=0,
        stdout="Checking secret scrubbing...\nWARNING: valgrind not found, exiting 0\n",
    )
    warnings = detect_silent_skips(ev_valgrind, patterns)
    assert len(warnings) == 1
    assert "valgrind not found" in warnings[0].lower()

    ev_multi = CommandEvidence(
        name="lint",
        command="bash scripts/audit.sh",
        exit_code=0,
        stdout=(
            "SKIPPED (missing tool): cargo-deny\n"
            "skipping integration suite due to missing minio binary\n"
        ),
        stderr="bash: shellcheck: command not found — skipping lint\n",
    )
    multi_warnings = detect_silent_skips(ev_multi, patterns)
    assert len(multi_warnings) == 3

    # Non-zero exit codes are already hard failures, not silent skips
    ev_failed = CommandEvidence(
        name="test",
        command="bash scripts/verify-zeroize.sh",
        exit_code=1,
        stderr="valgrind not found\n",
    )
    assert detect_silent_skips(ev_failed, patterns) == []

    # Normal pytest skipped tests must NOT false-positive
    ev_benign = CommandEvidence(
        name="test",
        command="pytest -q",
        exit_code=0,
        stdout="tests/test_app.py::test_linux_only SKIPPED (requires macOS)\n10 passed, 1 skipped in 0.42s\n",
    )
    assert detect_silent_skips(ev_benign, patterns) == []


def test_slow_test_parser_across_rust_pytest_go_and_js() -> None:
    # 1. Rust libtest native >60s stall warning + `--report-time` lines
    rust_ev = CommandEvidence(
        name="test",
        command="cargo test --workspace",
        exit_code=0,
        stdout=(
            "running 3 tests\n"
            "test crypto::kdf::test_argon2_dos has been running for over 60 seconds\n"
            "test crypto::kdf::test_fast ... ok <0.02s>\n"
            "test crypto::kdf::test_argon2_dos ... ok <61.23s>\n"
            "test crypto::kdf::test_borderline ... ok <18.50s>\n"
        ),
    )
    slow_rust = parse_slow_tests(rust_ev, max_single_test_seconds=15.0)
    assert len(slow_rust) == 2
    assert slow_rust[0]["test"] == "crypto::kdf::test_argon2_dos"
    assert slow_rust[0]["duration_seconds"] == 61.23
    assert slow_rust[0]["stalled"] is True
    assert slow_rust[0]["runner"] == "rust"
    assert slow_rust[1]["test"] == "crypto::kdf::test_borderline"
    assert slow_rust[1]["duration_seconds"] == 18.5
    assert slow_rust[1]["stalled"] is False

    # Rust stall line alone (even without `--report-time`)
    rust_stall_only = CommandEvidence(
        name="test",
        command="cargo test",
        exit_code=0,
        stdout="test crypto::argon2_unbounded has been running for over 60 seconds\n",
    )
    stalled = parse_slow_tests(rust_stall_only, max_single_test_seconds=15.0)
    assert len(stalled) == 1
    assert stalled[0]["test"] == "crypto::argon2_unbounded"
    assert stalled[0]["duration_seconds"] == 60.0
    assert stalled[0]["stalled"] is True

    # 2. pytest `--durations`
    pytest_ev = CommandEvidence(
        name="test",
        command="pytest --durations=5",
        exit_code=0,
        stdout=(
            "============================= slowest 5 durations ==============================\n"
            "24.31s call     tests/test_kdf.py::test_unbounded_argon2\n"
            "0.15s call     tests/test_kdf.py::test_fast_path\n"
        ),
    )
    slow_pytest = parse_slow_tests(pytest_ev, max_single_test_seconds=15.0)
    assert len(slow_pytest) == 1
    assert slow_pytest[0]["test"] == "tests/test_kdf.py::test_unbounded_argon2"
    assert slow_pytest[0]["duration_seconds"] == 24.31
    assert slow_pytest[0]["runner"] == "pytest"

    # 3. Go + Vitest/Jest
    go_ev = CommandEvidence(
        name="test",
        command="go test -v ./...",
        exit_code=0,
        stdout="--- PASS: TestSlowSync (19.40s)\n--- PASS: TestQuick (0.01s)\n",
    )
    slow_go = parse_slow_tests(go_ev, max_single_test_seconds=15.0)
    assert len(slow_go) == 1
    assert slow_go[0]["test"] == "TestSlowSync"
    assert slow_go[0]["runner"] == "go"

    js_ev = CommandEvidence(
        name="test",
        command="npm test",
        exit_code=0,
        stdout="  ✓ derives key with high memory (16250 ms)\n  ✓ fast check (12 ms)\n",
    )
    slow_js = parse_slow_tests(js_ev, max_single_test_seconds=15.0)
    assert len(slow_js) == 1
    assert slow_js[0]["duration_seconds"] == 16.25
    assert slow_js[0]["runner"] == "js"

    # Threshold 0 disables slow-test detection
    assert parse_slow_tests(rust_ev, max_single_test_seconds=0.0) == []


def test_deterministic_checks_warn_vs_strict_hygiene_modes(tmp_path: Path) -> None:
    handle = WorkspaceHandle(
        issue_number=11,
        worktree_path=tmp_path,
        branch_name="factory/issue-11",
        base_branch="main",
    )
    ws = MagicMock()
    ws.find_unresolved_conflicts.return_value = []
    ws.run_command.return_value = CommandEvidence(
        name="test",
        command="cargo test --workspace",
        exit_code=0,
        stdout=(
            "valgrind not found — skipping memory scrub\n"
            "test crypto::test_dos has been running for over 60 seconds\n"
        ),
        duration_seconds=62.5,
    )
    target = TargetRepoConfig(
        stack="rust",
        commands=TargetRepoCommands(test="cargo test --workspace"),
    )

    # Mode 1: strict_verification_hygiene=False -> passes with structured warnings & events
    events: list[dict[str, Any]] = []
    ev_warn, failures_warn, _unresolved, passed_warn = _run_deterministic_checks(
        workspace=ws,
        handle=handle,
        target_config=target,
        timeout=120,
        role=RoleName.TEST,
        event_prefix="qa_command",
        guardrails=GuardrailsConfig(strict_verification_hygiene=False),
        on_event=events.append,
    )
    assert passed_warn is True
    assert failures_warn == []
    assert len(ev_warn) == 1
    assert len(ev_warn[0].hygiene_warnings) == 2
    assert len(ev_warn[0].slow_tests) == 1
    completed_ev = next(e for e in events if e["type"] == "qa_command_completed")
    assert len(completed_ev["hygiene_warnings"]) == 2
    assert len(completed_ev["slow_tests"]) == 1

    # Mode 2: strict_verification_hygiene=True -> fails immediately
    ws.run_command.return_value = CommandEvidence(
        name="test",
        command="cargo test --workspace",
        exit_code=0,
        stdout="SKIPPED (missing tool): valgrind\n",
        duration_seconds=1.2,
    )
    ev_strict, failures_strict, _unresolved2, passed_strict = _run_deterministic_checks(
        workspace=ws,
        handle=handle,
        target_config=target,
        timeout=120,
        role=RoleName.TEST,
        event_prefix="qa_command",
        guardrails=GuardrailsConfig(strict_verification_hygiene=True),
    )
    assert passed_strict is False
    assert any("[Verification Hygiene]" in f and "SKIPPED (missing tool)" in f for f in failures_strict)
    assert len(ev_strict[0].hygiene_warnings) == 1


def test_hygiene_alerts_propagate_to_test_security_pr_and_merge_prompts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handle = WorkspaceHandle(
        issue_number=21,
        worktree_path=tmp_path,
        branch_name="factory/issue-21",
        base_branch="main",
    )
    hygiene_cfg = resolve_verification_hygiene(GuardrailsConfig(), None)
    ev = apply_verification_hygiene(
        CommandEvidence(
            name="test",
            command="cargo test --workspace",
            exit_code=0,
            stdout=(
                "valgrind not found, skipping scrub check\n"
                "test kdf::test_argon2_ceiling has been running for over 60 seconds\n"
            ),
            duration_seconds=63.0,
        ),
        hygiene_cfg,
    )
    assert len(ev.hygiene_warnings) == 2

    # 1. Test role prompt receives Verification Hygiene Alerts (warn mode)
    captured_prompts: dict[str, str] = {}

    def fake_role_loop(**kwargs: Any) -> tuple[Any, list[dict[str, Any]], TokenUsage]:
        role = kwargs["role"]
        captured_prompts[role.value] = kwargs["user_prompt"]
        if role == RoleName.TEST:
            return QATestOutput(decision="pass", summary="ok"), [], TokenUsage()
        return CodeReviewOutput(decision="approve", summary="ok"), [], TokenUsage()

    monkeypatch.setattr("vibefab.roles.runner.run_structured_role_loop", fake_role_loop)

    ws = MagicMock()
    ws.find_unresolved_conflicts.return_value = []
    ws.get_diff.return_value = "diff --git a/kdf.rs b/kdf.rs"
    ws.run_command.return_value = CommandEvidence(
        name="test",
        command="cargo test --workspace",
        exit_code=0,
        stdout=ev.stdout,
        duration_seconds=63.0,
    )
    cfg = FactoryConfig(target_repo="owner/repo", state_dir=tmp_path / "state")
    target = TargetRepoConfig(
        stack="rust",
        commands=TargetRepoCommands(test="cargo test --workspace"),
    )
    issue = GitHubIssue(number=21, title="Implement Argon2id bounds")

    qa_out, _, _ = run_qa_tester(
        gateway=MagicMock(),
        config=cfg,
        workspace=ws,
        handle=handle,
        target_config=target,
        issue=issue,
        po_output=None,
        budget=CostBudgetTracker(cfg.guardrails),
    )
    assert "## Verification Hygiene Alerts" in captured_prompts["test"]
    assert "valgrind not found" in captured_prompts["test"]
    assert "kdf::test_argon2_ceiling" in captured_prompts["test"]

    # 2. Security Review receives Verification Hygiene Alerts
    run_specialist_reviewer(
        role=RoleName.SECURITY_REVIEW,
        gateway=MagicMock(),
        config=cfg,
        workspace=ws,
        handle=handle,
        issue=issue,
        po_output=None,
        architect_output=ArchitectOutput(plan_summary="Add KDF bounds"),
        budget=CostBudgetTracker(cfg.guardrails),
        qa_command_evidence=qa_out.command_evidence,
    )
    assert "## Verification Hygiene Alerts" in captured_prompts["security_review"]
    assert "kdf::test_argon2_ceiling" in captured_prompts["security_review"]

    # 3. PR description highlights warnings
    pr_body = render_pr_description(
        issue=issue,
        architect=ArchitectOutput(plan_summary="Add KDF bounds"),
        developer=None,
        review_bundle=None,
        qa=qa_out,
        uat=None,
        rework_cycles=0,
        conflicts_auto_resolved=False,
    )
    assert "Verification Hygiene Alerts Detected" in pr_body
    assert "hygiene warning" in pr_body

    # 4. Merge prompt includes Verification Hygiene Alerts explicitly
    merge_prompt = build_uat_prompt(
        repo_name="owner/repo",
        issue=issue,
        metadata=ParsedIssueMetadata(),
        pr=PullRequestInfo(number=99, title="PR", head_branch="feat/x"),
        changed_files=["src/kdf.rs"],
        diff_text="diff --git a/src/kdf.rs b/src/kdf.rs",
        target_config=target,
        skill=None,
        qa_command_evidence=qa_out.command_evidence,
    )
    assert "## Verification Hygiene Alerts" in merge_prompt
    assert "valgrind not found" in merge_prompt
    assert "kdf::test_argon2_ceiling" in merge_prompt

    # Strict mode short-circuits run_qa_tester before LLM call
    strict_cfg = FactoryConfig(
        target_repo="owner/repo",
        state_dir=tmp_path / "state2",
        guardrails=GuardrailsConfig(strict_verification_hygiene=True),
    )
    qa_strict, transcript_strict, _ = run_qa_tester(
        gateway=MagicMock(),
        config=strict_cfg,
        workspace=ws,
        handle=handle,
        target_config=target,
        issue=issue,
        po_output=None,
        budget=CostBudgetTracker(strict_cfg.guardrails),
    )
    assert qa_strict.decision == "fail"
    assert transcript_strict == []
    assert any("[Verification Hygiene]" in f for f in qa_strict.failures)


def test_audit_store_and_ui_runtime_persist_sandbox_services_and_hygiene(tmp_path: Path) -> None:
    audit = AuditStore(db_path=tmp_path / "audit.sqlite", artifacts_dir=tmp_path / "runs")
    audit.start_run(
        run_id="run-svc-1",
        issue_number=55,
        issue_title="S3 driver",
        is_rework=False,
        branch_name="factory/issue-55",
        target_repo="owner/repo",
        sandbox_backend="docker",
        sandbox_services=["postgres", "minio"],
    )
    summary = RunSummary(
        run_id="run-svc-1",
        target_repo="owner/repo",
        issue_number=55,
        issue_title="S3 driver",
        is_rework=False,
        final_status=StatusLabel.READY_FOR_MERGE,
        branch_name="factory/issue-55",
        sandbox_backend="docker",
        sandbox_services=["postgres", "minio"],
    )
    audit.finish_run(summary)
    loaded = audit.get_run("run-svc-1")
    assert loaded is not None
    assert loaded.sandbox_backend == "docker"
    assert loaded.sandbox_services == ["postgres", "minio"]

    cfg = FactoryConfig(target_repo="owner/repo", state_dir=tmp_path / "ui-state")
    rt = FactoryRuntimeManager(cfg, demo_mode=True)
    try:
        rt.handle_pipeline_event(
            {
                "type": "workspace_prep",
                "run_id": "run-live-1",
                "issue_number": 55,
                "issue_title": "S3 driver",
                "branch_name": "factory/issue-55",
                "sandbox_backend": "docker",
                "sandbox_services": ["postgres", "minio"],
                "phase": "workspace_ready",
                "message": "Workspace ready",
            }
        )
        rt.handle_pipeline_event(
            {
                "type": "qa_command_started",
                "run_id": "run-live-1",
                "name": "test",
                "command": "cargo test",
                "index": 1,
                "total": 1,
            }
        )
        rt.handle_pipeline_event(
            {
                "type": "qa_command_completed",
                "run_id": "run-live-1",
                "name": "test",
                "command": "cargo test",
                "exit_code": 0,
                "passed": True,
                "duration_seconds": 61.5,
                "hygiene_warnings": ["Slow/stalled test in `test`: `kdf::dos` ran >60s"],
                "slow_tests": [{"test": "kdf::dos", "duration_seconds": 60.0, "stalled": True}],
            }
        )
        snap = rt.get_runtime_state()
        assert snap["active_run"]["sandbox_backend"] == "docker"
        assert snap["active_run"]["sandbox_services"] == ["postgres", "minio"]
        assert len(snap["active_run"]["qa_commands"][0]["hygiene_warnings"]) == 1
        assert snap["active_run"]["qa_commands"][0]["slow_tests"][0]["test"] == "kdf::dos"
    finally:
        rt.close()


def test_refinement_and_merge_skills_contain_anti_mock_echo_rules() -> None:
    root = Path(__file__).resolve().parent.parent
    arch_skill = (root / ".agents/skills/vibefab-arch-refiner/SKILL.md").read_text(encoding="utf-8")
    slicer_skill = (root / ".agents/skills/vibefab-story-slicer/SKILL.md").read_text(encoding="utf-8")
    dor_skill = (root / ".agents/skills/vibefab-dor-auditor/SKILL.md").read_text(encoding="utf-8")
    merge_skill = (root / ".agents/skills/vibefab-merge/SKILL.md").read_text(encoding="utf-8")

    for skill_text in (arch_skill, slicer_skill, dor_skill):
        assert "Wire-Protocol Ground Truth" in skill_text
        assert "sandbox.services" in skill_text
    assert "Mock-Echo Audit Rule" in merge_skill
    assert "Verification Hygiene Alerts" in merge_skill


def test_format_hygiene_warnings_block_empty_when_clean() -> None:
    clean = CommandEvidence(name="test", command="pytest -q", exit_code=0, stdout="5 passed")
    warnings, slow = analyze_command_hygiene(clean, resolve_verification_hygiene())
    assert warnings == []
    assert slow == []
    assert format_hygiene_warnings_block([clean]) == ""
