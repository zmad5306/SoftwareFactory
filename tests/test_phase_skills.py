"""Tests for Phase Skill Interface contracts, Plan build_brief, Grill Me onboarding, CLI, and UI API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from conftest import ScriptedGateway, json_response
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from vibefab.cli import app as cli_app
from vibefab.config import FactoryConfig, GuardrailsConfig, SkillsConfig
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.models import RoleName
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.skills import (
    ONBOARD_BRANCH_NAME,
    PHASE_SKILL_CONTRACTS,
    SKILL_CONTRACT_VERSION,
    OnboardingInterviewExchange,
    SkillGateError,
    compose_phase_system_prompt,
    onboard_repo_and_open_pr,
    onboard_repo_skills,
    run_onboarding_interview_turn,
    scaffold_phase_skills,
    validate_repo_skills,
)
from vibefab.ui.runtime import FactoryRuntimeManager
from vibefab.ui.server import create_app


def _write_valid_skill(repo: Path, phase: str, body: str = "# Checklist\n- Follow repo rules.") -> Path:
    contract = PHASE_SKILL_CONTRACTS[phase]
    dest = repo / contract.default_rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        f"---\nname: {contract.canonical_skill_name}\n"
        f"description: Test skill for {phase}\n"
        f"vibefab_phase: {phase}\n"
        f'contract_version: "{SKILL_CONTRACT_VERSION}"\n'
        f"---\n\n{body}\n",
        encoding="utf-8",
    )
    return dest


def test_validate_repo_skills_greenfield_and_smart_conditionals(tmp_path: Path) -> None:
    # Empty directory -> greenfield, no AGENTS.md, no UI surfaces
    report = validate_repo_skills(tmp_path)
    assert not report.ready
    assert report.is_greenfield is True
    assert report.has_agents_md is False
    assert report.has_ui_surfaces is False
    assert "ux_ui_review" not in report.missing_required
    assert "spec" in report.missing_required
    assert "plan" in report.missing_required
    assert "build" in report.missing_required
    assert "security_review" in report.missing_required  # default protected_paths exist

    # Add a frontend component -> ux_ui_review becomes required automatically
    (tmp_path / "ui" / "App.tsx").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "ui" / "App.tsx").write_text("export const App = () => <div />;\n", encoding="utf-8")
    report_ui = validate_repo_skills(tmp_path)
    assert report_ui.has_ui_surfaces is True
    assert "ux_ui_review" in report_ui.missing_required

    # Explicitly disable ux_ui_review in .vibefab.yml
    (tmp_path / ".vibefab.yml").write_text(
        "stack: node\nskills:\n  phases:\n    ux_ui_review: disabled\n",
        encoding="utf-8",
    )
    report_disabled = validate_repo_skills(tmp_path)
    ux_status = next(p for p in report_disabled.phases if p.phase == "ux_ui_review")
    assert ux_status.status == "disabled"
    assert ux_status.required is False


def test_validate_repo_skills_rejects_bad_frontmatter_and_oversized_body(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("# Agent Guidelines\n", encoding="utf-8")
    for phase in ("spec", "plan", "build", "test", "code_review", "security_review", "accept"):
        _write_valid_skill(tmp_path, phase)
    assert validate_repo_skills(tmp_path).ready is True

    # Wrong vibefab_phase
    spec_path = tmp_path / PHASE_SKILL_CONTRACTS["spec"].default_rel_path
    spec_path.write_text(
        '---\nname: vibefab-spec\nvibefab_phase: plan\ncontract_version: "1.0"\n---\n\n# Wrong\n',
        encoding="utf-8",
    )
    bad_phase = validate_repo_skills(tmp_path)
    assert not bad_phase.ready
    assert "spec" in bad_phase.invalid_required

    # Exceeding max_chars budget
    _write_valid_skill(tmp_path, "spec", body="x" * (PHASE_SKILL_CONTRACTS["spec"].max_chars + 100))
    too_big = validate_repo_skills(tmp_path)
    assert not too_big.ready
    assert "spec" in too_big.invalid_required


def test_compose_phase_system_prompt_preserves_core_envelope(tmp_path: Path) -> None:
    _write_valid_skill(tmp_path, "security_review", body="## Veil Checks\n- Reject raw key logging.")
    report = validate_repo_skills(tmp_path)
    skill = report.resolved_skills["security_review"]
    composed = compose_phase_system_prompt(RoleName.SECURITY_REVIEW, skill)
    assert "Security Review specialist in VibeFab" in composed
    assert "Repository Phase Skill: `vibefab-security-review`" in composed
    assert "Reject raw key logging." in composed
    assert "Never violate VibeFab's tool permissions" in composed


def test_grill_me_interview_greenfield_and_scaffold_onboarding(tmp_path: Path) -> None:
    # Turn 1 on greenfield repo asks Stack & Language first
    turn1 = run_onboarding_interview_turn(tmp_path, use_frontier=False)
    assert turn1.done is False
    assert "Stack" in turn1.topic
    assert len(turn1.options) >= 2

    exchanges = [
        OnboardingInterviewExchange(
            question=turn1.question,
            topic=turn1.topic,
            answer="Rust Workspace: cargo fmt, clippy -D warnings, and cargo test.",
            selected_option_id="rust",
        )
    ]
    # Turn 2 asks about AGENTS.md because AGENTS.md is missing
    turn2 = run_onboarding_interview_turn(tmp_path, exchanges=exchanges, use_frontier=False)
    assert turn2.done is False
    assert "AGENTS.md" in turn2.topic

    exchanges.append(
        OnboardingInterviewExchange(
            question=turn2.question,
            topic=turn2.topic,
            answer="Fail-closed security & explicit errors",
            selected_option_id="fail_closed",
        )
    )

    # Onboard with offline scaffolding + interview decisions
    res = scaffold_phase_skills(
        tmp_path,
        interview_exchanges=exchanges,
        write_files=True,
    )
    assert res.validation_after.ready is True
    assert res.validation_after.has_agents_md is True
    assert "AGENTS.md" in res.written_paths
    agents_text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "Rust Workspace" in agents_text
    assert "Fail-closed security" in agents_text


def test_frontier_mock_onboarding_and_pr_creation(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, _seed = disposable_repo
    cfg = FactoryConfig(
        target_repo="sandbox/calculator",
        default_branch="main",
        state_dir=tmp_path / ".factory-state",
        repo_clone_url=str(origin),
        skills=SkillsConfig(
            gate_mode="auto_onboard",
            onboard_provider="mock",
            auto_onboard_open_pr=True,
        ),
    )
    gh = InMemoryGitHubControlPlane(repo="sandbox/calculator")
    orch = FactoryOrchestrator(cfg, github=gh)

    result = onboard_repo_and_open_pr(
        config=cfg,
        workspace=orch.workspace,
        github=gh,
        provider_name="mock",
    )
    assert result.used_frontier is True
    assert result.validation_after.ready is True
    assert result.validation_after.has_agents_md is True
    assert result.branch_name == ONBOARD_BRANCH_NAME
    assert result.pr_number is not None
    assert "AGENTS.md" in result.written_paths
    assert len(gh.list_open_prs()) == 1


def test_pipeline_strict_gate_and_auto_onboard_with_build_brief(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, _seed = disposable_repo

    # 1. Strict gate blocks before calling LLM
    strict_cfg = FactoryConfig(
        target_repo="sandbox/calculator",
        default_branch="main",
        state_dir=tmp_path / ".state-strict",
        repo_clone_url=str(origin),
        skills=SkillsConfig(gate_mode="strict"),
        guardrails=GuardrailsConfig(max_rework_cycles=1),
    )
    gh_strict = InMemoryGitHubControlPlane(repo="sandbox/calculator")
    gh_strict.create_issue(
        number=1,
        title="Add subtract helper",
        body="## Acceptance Criteria\n- [ ] Add `subtract(a, b)` to calculator.py\n",
        labels=["status:ready", "priority:P1"],
    )
    called_strict = False

    def _never_called(role: RoleName, msgs: list[dict[str, Any]], idx: int) -> Any:
        nonlocal called_strict
        called_strict = True
        return json_response({})

    orch_strict = FactoryOrchestrator(
        strict_cfg,
        github=gh_strict,
        gateway=ScriptedGateway(_never_called),
    )
    with pytest.raises(SkillGateError):
        orch_strict.run_issue(1)
    assert called_strict is False

    # 2. Auto-onboard mode generates skills in-memory and injects them + Plan's build_brief into Build
    auto_cfg = FactoryConfig(
        target_repo="sandbox/calculator",
        default_branch="main",
        state_dir=tmp_path / ".state-auto",
        repo_clone_url=str(origin),
        skills=SkillsConfig(
            gate_mode="auto_onboard",
            onboard_provider="mock",
            auto_onboard_open_pr=False,
        ),
        guardrails=GuardrailsConfig(max_rework_cycles=1),
    )
    gh_auto = InMemoryGitHubControlPlane(repo="sandbox/calculator")
    gh_auto.create_issue(
        number=1,
        title="Add subtract helper",
        body="## Acceptance Criteria\n- [ ] Add `subtract(a, b)` to calculator.py\n",
        labels=["status:ready", "priority:P1"],
    )
    seen_system_prompts: dict[RoleName, str] = {}
    seen_build_user_prompt = ""

    def _scripted(role: RoleName, msgs: list[dict[str, Any]], idx: int) -> Any:
        nonlocal seen_build_user_prompt
        seen_system_prompts[role] = str(msgs[0].get("content") or "")
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add subtract helper",
                    "acceptance_criteria": ["Add subtract(a, b) to calculator.py"],
                    "out_of_scope": [],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Add subtract helper",
                    "files_to_modify": ["calculator.py"],
                    "test_plan": ["test_subtract"],
                    "build_brief": [
                        "Reuse pure integer signature from calculator.py::add",
                        "Run `pytest -q test_calculator.py` for fast iteration",
                    ],
                    "risk_surfaces": [],
                }
            )
        if role == RoleName.BUILD:
            seen_build_user_prompt = str(msgs[1].get("content") or "")
            return json_response(
                {
                    "summary": "Verified calculator",
                    "files_changed": [],
                    "conflicts_resolved": False,
                    "local_checks_passed": True,
                    "notes": "",
                }
            )
        if role == RoleName.TEST:
            return json_response(
                {"decision": "pass", "summary": "Tests pass", "failures": [], "notes": ""}
            )
        if role == RoleName.CODE_REVIEW:
            return json_response({"decision": "approve", "summary": "Looks good", "findings": []})
        if role == RoleName.ACCEPT:
            return json_response(
                {
                    "decision": "accept",
                    "summary": "Accepted",
                    "criteria_results": [
                        {"criterion": "Add subtract(a, b)", "passed": True, "evidence": "ok"}
                    ],
                    "feedback": "",
                }
            )
        return json_response({})

    orch_auto = FactoryOrchestrator(
        auto_cfg,
        github=gh_auto,
        gateway=ScriptedGateway(_scripted),
    )
    summary = orch_auto.run_issue(1)
    assert summary.final_status.value == "status:ready-for-merge"
    assert "Repository Phase Skill: `vibefab-spec`" in seen_system_prompts[RoleName.SPEC]
    assert "Repository Phase Skill: `vibefab-plan`" in seen_system_prompts[RoleName.PLAN]
    assert "Repository Phase Skill: `vibefab-build`" in seen_system_prompts[RoleName.BUILD]
    assert "Repository Phase Skill: `vibefab-code-review`" in seen_system_prompts[RoleName.CODE_REVIEW]
    assert "Issue-Specific Build Brief (Compiled by Plan)" in seen_build_user_prompt
    assert "Reuse pure integer signature from calculator.py::add" in seen_build_user_prompt
    assert seen_build_user_prompt.count("Reuse pure integer signature from calculator.py::add") == 1
    assert '"build_brief"' not in seen_build_user_prompt


def test_cli_skills_contract_check_and_onboard(tmp_path: Path) -> None:
    runner = CliRunner()

    contract_res = runner.invoke(cli_app, ["skills", "contract"])
    assert contract_res.exit_code == 0
    assert "contract_version: 1.0" in contract_res.stdout
    assert "plan" in contract_res.stdout
    assert "build" in contract_res.stdout

    # Check fails before onboarding
    check_before = runner.invoke(cli_app, ["skills", "check", "--repo-path", str(tmp_path)])
    assert check_before.exit_code == 1

    # Onboard offline templates
    onboard_res = runner.invoke(
        cli_app,
        ["skills", "onboard", "--repo-path", str(tmp_path), "--no-frontier"],
    )
    assert onboard_res.exit_code == 0
    assert (tmp_path / "AGENTS.md").is_file()

    # Check passes after onboarding
    check_after = runner.invoke(cli_app, ["skills", "check", "--repo-path", str(tmp_path)])
    assert check_after.exit_code == 0


def test_ui_api_skills_status_interview_and_onboard_demo_mode(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        target_repo="demo/app",
        state_dir=tmp_path / ".demo-state",
    )
    runtime = FactoryRuntimeManager(cfg, demo_mode=True)
    client = TestClient(create_app(runtime))

    st_resp = client.get("/api/skills/status")
    assert st_resp.status_code == 200
    st = st_resp.json()
    assert st["demo_mode"] is True
    assert st["report"]["ready"] is False

    iv_resp = client.post("/api/skills/interview", json={"exchanges": [], "use_frontier": False})
    assert iv_resp.status_code == 200
    iv = iv_resp.json()
    assert iv["done"] is False
    assert iv["question"]

    ob_resp = client.post(
        "/api/skills/onboard",
        json={
            "use_frontier": False,
            "include_agents_md": True,
            "dry_run": False,
            "interview_exchanges": [
                {"question": iv["question"], "topic": iv["topic"], "answer": "Strict lints"}
            ],
        },
    )
    assert ob_resp.status_code == 200
    ob = ob_resp.json()
    assert ob["status"]["report"]["ready"] is True
    assert ob["generated_agents_md"]
    assert "Strict lints" in ob["generated_agents_md"]


def test_onboard_repo_skills_with_mock_frontier_writes_valid_files(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    res = onboard_repo_skills(
        tmp_path,
        provider_name="mock",
        use_frontier=True,
        write_files=True,
    )
    assert res.used_frontier is True
    assert res.validation_after.ready is True
    assert res.validation_after.has_agents_md is True
    assert (tmp_path / "AGENTS.md").is_file()
    assert (tmp_path / ".agents/skills/vibefab-plan/SKILL.md").is_file()
    assert (tmp_path / ".agents/skills/vibefab-parent-accept/SKILL.md").is_file()


def test_legacy_contract_version_1_0_skills_remain_valid_without_system_audit(tmp_path: Path) -> None:
    """Existing repos with minimal contract_version 1.0 skills stay 100% ready even without system_audit."""
    (tmp_path / "AGENTS.md").write_text("# Existing Repo Guidelines\n", encoding="utf-8")
    for phase in ("spec", "plan", "build", "test", "code_review", "security_review", "accept"):
        _write_valid_skill(tmp_path, phase, body=f"# Legacy {phase}\n- Keep diffs small.")

    report = validate_repo_skills(tmp_path)
    assert report.ready is True
    assert report.missing_required == []
    assert report.invalid_required == []

    audit_status = next(p for p in report.phases if p.phase == "system_audit")
    assert audit_status.requirement == "optional"
    assert audit_status.required is False
    assert audit_status.status == "optional_missing"


def test_optional_system_audit_skill_recognized_when_present_and_scaffoldable(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("# Repo Guidelines\n", encoding="utf-8")
    for phase in ("spec", "plan", "build", "test", "code_review", "security_review", "accept"):
        _write_valid_skill(tmp_path, phase)

    assert "system_audit" in PHASE_SKILL_CONTRACTS
    assert PHASE_SKILL_CONTRACTS["system_audit"].requirement == "optional"
    assert PHASE_SKILL_CONTRACTS["system_audit"].read_only is True

    # Absent -> optional_missing, repo still ready
    before = validate_repo_skills(tmp_path)
    assert before.ready is True
    assert "system_audit" not in before.resolved_skills

    # Explicitly scaffold optional system_audit overlay -> recognized as status=ok
    scaffolded = scaffold_phase_skills(tmp_path, phases=["system_audit"], write_files=True)
    assert ".agents/skills/vibefab-system-audit/SKILL.md" in scaffolded.written_paths
    after = validate_repo_skills(tmp_path)
    assert after.ready is True
    assert "system_audit" in after.resolved_skills
    audit_status = next(p for p in after.phases if p.phase == "system_audit")
    assert audit_status.status == "ok"
    assert audit_status.required is False

    # Legacy overlay without contract_version is also accepted with warning
    overlay_path = tmp_path / ".agents/skills/vibefab-system-audit/SKILL.md"
    overlay_path.write_text(
        "---\nname: vibefab-system-audit\ndescription: Custom audit\nvibefab_role: system_audit\n---\n\n# Audit\n- Check parity.\n",
        encoding="utf-8",
    )
    legacy_report = validate_repo_skills(tmp_path)
    assert legacy_report.ready is True
    assert "system_audit" in legacy_report.resolved_skills


def test_generated_offline_and_mock_frontier_skills_include_modern_harness_contracts(
    tmp_path: Path,
) -> None:
    """Verify both offline scaffolding and mock-Frontier onboarding emit all modern phase guidance."""
    all_target_phases = [
        "spec",
        "plan",
        "build",
        "test",
        "code_review",
        "security_review",
        "accept",
        "merge",
    ]
    for mode_name, use_frontier in (("offline", False), ("mock_frontier", True)):
        repo = tmp_path / mode_name
        repo.mkdir(parents=True, exist_ok=True)
        (repo / "pyproject.toml").write_text("[project]\nname='modern-app'\n", encoding="utf-8")
        (repo / ".vibefab.yml").write_text(
            "stack: python\n"
            "commands:\n"
            "  lint: ruff check .\n"
            "  test: pytest -q\n"
            "adversarial_security_paths:\n"
            "  - src/auth/**\n"
            "conformance_suites:\n"
            "  - tests/conformance/**\n"
            "merge:\n"
            "  enabled: true\n",
            encoding="utf-8",
        )

        res = onboard_repo_skills(
            repo,
            phases=all_target_phases,
            use_frontier=use_frontier,
            provider_name="mock" if use_frontier else None,
            write_files=True,
        )
        assert res.validation_after.ready is True, mode_name

        # AGENTS.md emphasizes human-story wiring, zero stubs, and fast targeted tests
        agents_md = (repo / "AGENTS.md").read_text(encoding="utf-8")
        assert "Human-Story Wiring" in agents_md
        assert "NotImplementedError" in agents_md
        assert "targeted_test_command" in agents_md

        # Spec: human-story granularity (no Part 1/Part 2 micro-splitting)
        spec_md = res.generated_skills["spec"].instructions
        assert "Human-Story Granularity" in spec_md
        assert "Part 1" in spec_md

        # Plan: write allowlist, build_brief, targeted_test_command, build_steps
        plan_md = res.generated_skills["plan"].instructions
        assert "files_to_modify" in plan_md
        assert "write allowlist" in plan_md.lower()
        assert "build_brief" in plan_md
        assert "targeted_test_command" in plan_md
        assert "build_steps" in plan_md

        # Build: Symbol Compass, Multi-Step Build Progress, allowlist, targeted_test_command, zero stubs
        build_md = res.generated_skills["build"].instructions
        assert "Symbol Compass" in build_md
        assert "Multi-Step Build Progress" in build_md
        assert "write allowlist" in build_md.lower()
        assert "targeted_test_command" in build_md
        assert "NotImplementedError" in build_md
        assert len(build_md) <= PHASE_SKILL_CONTRACTS["build"].max_chars

        # Test: conformance anti-carve-out, fail-closed verification hygiene, >15s latency, sidecars
        test_md = res.generated_skills["test"].instructions
        assert "Conformance Anti-Carve-Out" in test_md
        assert "tests/conformance/**" in test_md
        assert "Fail-Closed Verification Hygiene" in test_md
        assert ">15s" in test_md
        assert "Sandbox Sidecars" in test_md

        # Security Review: adversarial threat-model checks
        sec_md = res.generated_skills["security_review"].instructions
        assert "Malleability" in sec_md
        assert "Pre-Auth DoS" in sec_md
        assert "TOCTOU" in sec_md
        assert "Zeroization" in sec_md
        assert "src/auth/**" in sec_md

        # Merge: trust CommandEvidence, Mock-Echo, Conformance Anti-Carve-Out, Consolidated Adversarial Security
        merge_md = res.generated_skills["merge"].instructions
        assert "CommandEvidence" in merge_md
        assert "Mock-Echo" in merge_md
        assert "Conformance Anti-Carve-Out" in merge_md
        assert "Consolidated Adversarial Security" in merge_md


def test_onboarding_resolves_standard_tier_by_default_and_respects_overrides(
    tmp_path: Path,
) -> None:
    """SkillsConfig defaults to Frontier tier `standard` (via router.frontier_tiers.standard) when unpinned."""
    from vibefab.config import FrontierTierSpec
    from vibefab.frontier import FrontierProvider, FrontierTurnRequest, FrontierTurnResult
    from vibefab.skills import resolve_onboarding_model_effort

    # 1. Default FactoryConfig resolves antigravity standard tier (gemini-helium / medium), not gemini-4-neon / high
    default_cfg = FactoryConfig(target_repo="owner/demo", state_dir=tmp_path / ".state-default")
    assert default_cfg.skills.onboard_tier == "standard"
    assert default_cfg.skills.onboard_model == ""
    assert default_cfg.skills.onboard_effort == ""
    prov, model, effort = resolve_onboarding_model_effort(factory_config=default_cfg)
    assert prov == "antigravity"
    assert model == "gemini-helium"
    assert effort == "medium"

    # 2. Respects custom router.frontier_tiers.standard for both interview and onboarding calls
    custom_cfg = FactoryConfig(target_repo="owner/demo", state_dir=tmp_path / ".state-custom")
    custom_cfg.router.frontier_tiers.standard = FrontierTierSpec(
        model="custom-standard-model",
        effort="medium",
    )

    recorded: list[FrontierTurnRequest] = []

    class _CapturingProvider(FrontierProvider):
        name = "antigravity"
        default_model = "gemini-4-neon"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(
            self,
            request: FrontierTurnRequest,
            *,
            on_event: Any = None,
            cancel_event: Any = None,
        ) -> FrontierTurnResult:
            recorded.append(request)
            if request.stage == "skills_interview":
                return FrontierTurnResult(
                    provider="antigravity",
                    model=request.model,
                    effort=request.effort,
                    payload={"done": True, "summary": "Ready", "decisions_locked": ["Use postgres"]},
                )
            return FrontierTurnResult(
                provider="antigravity",
                model=request.model,
                effort=request.effort,
                payload={"summary": "Onboarded", "agents_md": "# AGENTS\n", "skills": []},
            )

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='tier-test'\n", encoding="utf-8")

    iv_turn = run_onboarding_interview_turn(
        repo,
        factory_config=custom_cfg,
        use_frontier=True,
        frontier_provider=_CapturingProvider(),
    )
    assert iv_turn.done is True
    assert iv_turn.model == "custom-standard-model"
    assert iv_turn.effort == "medium"
    assert "adversarial_security_paths" in recorded[0].prompt
    assert "conformance_suites" in recorded[0].prompt

    ob_res = onboard_repo_skills(
        repo,
        factory_config=custom_cfg,
        phases=["plan"],
        use_frontier=True,
        write_files=False,
        frontier_provider=_CapturingProvider(),
    )
    assert ob_res.model == "custom-standard-model"
    assert ob_res.effort == "medium"
    assert "build_steps" in recorded[1].prompt
    assert "Mock-Echo" in recorded[1].prompt

    # 3. Explicit onboard_model / onboard_effort pin overrides tier default
    pinned_cfg = FactoryConfig(
        target_repo="owner/demo",
        state_dir=tmp_path / ".state-pinned",
        skills=SkillsConfig(onboard_model="pinned-deep", onboard_effort="high"),
    )
    _, pinned_m, pinned_e = resolve_onboarding_model_effort(factory_config=pinned_cfg)
    assert pinned_m == "pinned-deep"
    assert pinned_e == "high"


def test_parent_accept_optional_skill_and_repo_rules_injection(tmp_path: Path) -> None:
    """Parent Acceptance supports optional `vibefab-parent-accept` (falling back to `vibefab-accept`)
    and injects `AGENTS.md` + language-generic scope discipline into the Frontier prompt."""
    from vibefab.models import GitHubIssue
    from vibefab.rescope.executor import _load_parent_accept_skill, build_parent_acceptance_prompt

    assert "parent_accept" in PHASE_SKILL_CONTRACTS
    assert PHASE_SKILL_CONTRACTS["parent_accept"].requirement == "optional"
    assert PHASE_SKILL_CONTRACTS["parent_accept"].read_only is True

    # 1. Empty repo returns ("", "") without error
    assert _load_parent_accept_skill(tmp_path) == ("", "")

    # 2. Falls back to vibefab-accept when vibefab-parent-accept is absent
    accept_file = tmp_path / ".agents" / "skills" / "vibefab-accept" / "SKILL.md"
    accept_file.parent.mkdir(parents=True, exist_ok=True)
    accept_file.write_text(
        "---\nname: vibefab-accept\nvibefab_phase: accept\ncontract_version: \"1.0\"\n---\n"
        "# Accept Fallback Rules\nCheck every AC.\n",
        encoding="utf-8",
    )
    rel_fb, body_fb = _load_parent_accept_skill(tmp_path)
    assert rel_fb == ".agents/skills/vibefab-accept/SKILL.md"
    assert "Accept Fallback Rules" in body_fb

    # 3. Dedicated vibefab-parent-accept takes precedence over vibefab-accept
    pa_file = tmp_path / ".agents" / "skills" / "vibefab-parent-accept" / "SKILL.md"
    pa_file.parent.mkdir(parents=True, exist_ok=True)
    pa_file.write_text(
        "---\nname: vibefab-parent-accept\nvibefab_phase: parent_accept\ncontract_version: \"1.0\"\n---\n"
        "# User Story Acceptance Rules\n- Verify end-to-end zero-knowledge flow.\n",
        encoding="utf-8",
    )
    rel_pa, body_pa = _load_parent_accept_skill(tmp_path)
    assert rel_pa == ".agents/skills/vibefab-parent-accept/SKILL.md"
    assert "zero-knowledge flow" in body_pa

    # 4. Prompt injects AGENTS.md + skill body and stays language-generic
    parent = GitHubIssue(number=15, title="End-to-End Privacy", body="AC1: Encrypted end to end.")
    sub = GitHubIssue(number=39, title="Client Gate", body="Verifies before decrypt.", state="closed")
    prompt = build_parent_acceptance_prompt(
        repo_name="owner/demo",
        parent=parent,
        sub_issues=[sub],
        completed_issue=sub,
        repo_instructions_source="AGENTS.md",
        repo_instructions="- Never leak secrets to logs.",
        parent_accept_skill_path=rel_pa,
        parent_accept_skill_body=body_pa,
    )
    assert "## Repository Agent Instructions (`AGENTS.md`)" in prompt
    assert "Never leak secrets to logs." in prompt
    assert "## Repository User-Story Acceptance Rules (`.agents/skills/vibefab-parent-accept/SKILL.md`)" in prompt
    assert "zero-knowledge flow" in prompt
    assert "Stay strictly within the PO Parent Story & repository rules" in prompt
    assert "InMemory/Postgres" not in prompt
    assert "orphaned traits" not in prompt

    # 5. Explicit .vibefab.yml skills.phases override + disabled toggle
    from vibefab.config import TargetRepoConfig, TargetRepoSkillsConfig

    custom_skill = tmp_path / "docs" / "custom-parent-accept.md"
    custom_skill.parent.mkdir(parents=True, exist_ok=True)
    custom_skill.write_text("# Custom PO Sign-off\nVerify CLI and server parity.\n", encoding="utf-8")
    custom_cfg = TargetRepoConfig(
        skills=TargetRepoSkillsConfig(phases={"parent-accept": "docs/custom-parent-accept.md"})
    )
    rel_custom, body_custom = _load_parent_accept_skill(tmp_path, target_config=custom_cfg)
    assert rel_custom == "docs/custom-parent-accept.md"
    assert "Verify CLI and server parity." in body_custom

    disabled_cfg = TargetRepoConfig(
        skills=TargetRepoSkillsConfig(phases={"parent_accept": "disabled"})
    )
    assert _load_parent_accept_skill(tmp_path, target_config=disabled_cfg) == ("", "")

    # 6. Skill creator auto-includes `parent_accept` unless disabled, while keeping validation non-blocking
    fresh_repo = tmp_path / "fresh_repo"
    fresh_repo.mkdir()
    (fresh_repo / "pyproject.toml").write_text("[project]\nname='fresh'\n", encoding="utf-8")
    onboarded = scaffold_phase_skills(fresh_repo, write_files=True)
    assert "parent_accept" in onboarded.target_phases
    assert ".agents/skills/vibefab-parent-accept/SKILL.md" in onboarded.written_paths
    assert (fresh_repo / ".agents/skills/vibefab-parent-accept/SKILL.md").is_file()

    # Removing vibefab-parent-accept keeps validation ready (non-blocking optional)
    (fresh_repo / ".agents/skills/vibefab-parent-accept/SKILL.md").unlink()
    rep_after_unlink = validate_repo_skills(fresh_repo)
    assert rep_after_unlink.ready is True

    # Explicit disable skips parent_accept during onboarding
    (fresh_repo / ".vibefab.yml").write_text(
        "stack: python\nskills:\n  phases:\n    parent_accept: disabled\n",
        encoding="utf-8",
    )
    onboarded_disabled = scaffold_phase_skills(fresh_repo, write_files=True)
    assert "parent_accept" not in onboarded_disabled.target_phases
    assert not (fresh_repo / ".agents/skills/vibefab-parent-accept/SKILL.md").exists()


