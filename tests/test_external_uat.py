"""Tests for external UAT config, issue metadata, skill discovery, providers, and pipeline contract."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from conftest import ScriptedGateway, json_response
from fastapi.testclient import TestClient

from vibefab.config import (
    DEFAULT_UAT_EFFORT,
    DEFAULT_UAT_MODEL,
    DEFAULT_UAT_PROVIDER,
    ExternalUATConfig,
    FactoryConfig,
    TargetRepoConfig,
)
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.issue_parser import parse_issue_metadata
from vibefab.llm import LLMResponse
from vibefab.models import (
    GitHubIssue,
    ParsedIssueMetadata,
    PullRequestInfo,
    RoleName,
    StatusLabel,
)
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.uat import (
    UAT_APPROVAL_MARKER,
    UAT_REJECTION_MARKER,
    AntigravityCLIProvider,
    CustomCommandUATProvider,
    ExternalUATProvider,
    ExternalUATRequest,
    ExternalUATRunResult,
    ExternalUATVerdict,
    MockExternalUATProvider,
    UATCriterionCheck,
    UATFinding,
    UATProviderError,
    UATProviderRegistry,
    build_uat_prompt,
    discover_uat_skill,
    extract_verdict_from_text,
    resolve_uat_settings,
)
from vibefab.ui.demo import create_demo_runtime
from vibefab.ui.server import create_app

# ---------------------------------------------------------------------------
# 1. Per-issue UAT metadata parsing
# ---------------------------------------------------------------------------


def test_issue_parser_extracts_nested_uat_metadata() -> None:
    issue = GitHubIssue(
        number=42,
        title="Add OAuth2 PKCE",
        body=(
            "<!-- factory-meta\n"
            "depends_on: [#10]\n"
            "uat:\n"
            "  provider: antigravity\n"
            "  model: carbon\n"
            "  effort: xhigh\n"
            "  skill: security-uat\n"
            "owner: platform\n"
            "-->\n\n"
            "## Acceptance Criteria\n"
            "- [ ] PKCE verifier enforced\n"
        ),
        labels=["status:ready", "priority:P1"],
    )
    meta = parse_issue_metadata(issue)
    assert meta.depends_on == [10]
    assert meta.uat.provider == "antigravity"
    assert meta.uat.model == "carbon"
    assert meta.uat.effort == "xhigh"
    assert meta.uat.skill == "security-uat"
    assert meta.uat.has_overrides is True
    assert meta.extra == {"owner": "platform"}


def test_issue_parser_extracts_flat_markdown_and_label_precedence() -> None:
    issue = GitHubIssue(
        number=43,
        title="Update billing webhook",
        body=(
            "<!-- factory-meta\n"
            "uat_model: neon\n"
            "uat_effort: medium\n"
            "-->\n\n"
            "UAT Provider: command\n"
            "UAT Model: helium\n"
            "UAT Effort: low\n"
            "UAT Skill: repo-uat\n"
        ),
        labels=[
            "status:ready",
            "uat-model:gemini-4-carbon",
            "uat-effort:xhigh",
        ],
    )
    meta = parse_issue_metadata(issue)
    # Labels win over factory-meta which wins over plain markdown lines.
    assert meta.uat.provider == "command"
    assert meta.uat.model == "gemini-4-carbon"
    assert meta.uat.effort == "xhigh"
    assert meta.uat.skill == "repo-uat"


# ---------------------------------------------------------------------------
# 2. Skill discovery (convention & config) and settings resolution
# ---------------------------------------------------------------------------


def test_skill_discovery_convention_and_frontmatter(tmp_path: Path) -> None:
    skill_dir = tmp_path / ".agents" / "skills" / "factory-uat"
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "references" / "checklist.md").write_text("# Checklist\n", encoding="utf-8")
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: factory-uat\n"
        "description: Runs repo UAT checks.\n"
        "---\n\n"
        "# Repo UAT\nRun pytest and check AC.\n",
        encoding="utf-8",
    )

    skill = discover_uat_skill(tmp_path)
    assert skill is not None
    assert skill.name == "factory-uat"
    assert skill.path == ".agents/skills/factory-uat/SKILL.md"
    assert skill.source == "convention"
    assert skill.description == "Runs repo UAT checks."
    assert "Run pytest" in skill.instructions
    assert skill.bundled_files == ["references/checklist.md"]


def test_skill_discovery_scans_frontmatter_factory_role(tmp_path: Path) -> None:
    custom_dir = tmp_path / ".agents" / "skills" / "veil-acceptance"
    custom_dir.mkdir(parents=True)
    (custom_dir / "SKILL.md").write_text(
        "---\nname: veil-acceptance\nfactory_role: uat\ndescription: Veil UAT\n---\nCheck cargo.\n",
        encoding="utf-8",
    )
    skill = discover_uat_skill(tmp_path)
    assert skill is not None
    assert skill.name == "veil-acceptance"
    assert skill.source == "convention"


def test_resolve_uat_settings_defaults_and_precedence(tmp_path: Path) -> None:
    # Smart defaults when nothing is configured
    defaults = resolve_uat_settings(
        factory_uat=ExternalUATConfig(),
        target_config=TargetRepoConfig(),
        issue_metadata=ParsedIssueMetadata(),
        worktree_path=tmp_path,
    )
    assert defaults.enabled is False
    assert defaults.provider == DEFAULT_UAT_PROVIDER == "antigravity"
    assert defaults.model == DEFAULT_UAT_MODEL == "gemini-4-neon"
    assert defaults.effort == DEFAULT_UAT_EFFORT == "high"
    assert defaults.skill is None

    # Repo .factory.yml enables UAT and sets defaults; issue overrides model/effort; CLI overrides effort
    (tmp_path / ".agents" / "skills" / "custom-uat").mkdir(parents=True)
    (tmp_path / ".agents" / "skills" / "custom-uat" / "SKILL.md").write_text(
        "---\nname: custom-uat\n---\nVerify all tests.\n",
        encoding="utf-8",
    )
    (tmp_path / ".factory.yml").write_text(
        "stack: rust\n"
        "uat:\n"
        "  enabled: true\n"
        "  skill: custom-uat\n"
        "  model: gemini-4-neon\n"
        "  effort: medium\n",
        encoding="utf-8",
    )
    target_cfg = TargetRepoConfig.load_or_detect(tmp_path)
    issue = GitHubIssue(
        number=5,
        title="Hard crypto story",
        body="<!-- factory-meta\nuat_model: carbon\nuat_effort: high\n-->\n",
    )
    issue_meta = parse_issue_metadata(issue)

    resolved = resolve_uat_settings(
        factory_uat=ExternalUATConfig(enabled=False),
        target_config=target_cfg,
        issue_metadata=issue_meta,
        worktree_path=tmp_path,
        cli_effort="xhigh",
    )
    assert resolved.enabled is True
    assert resolved.sources["enabled"] == "repo_config"
    assert resolved.model == "carbon"
    assert resolved.sources["model"] == "issue"
    assert resolved.effort == "xhigh"
    assert resolved.sources["effort"] == "cli"
    assert resolved.skill is not None
    assert resolved.skill.name == "custom-uat"
    assert resolved.skill.source == "repo_config"


# ---------------------------------------------------------------------------
# 3. Antigravity CLI provider & extensible registry / custom command
# ---------------------------------------------------------------------------


def test_antigravity_provider_normalization_and_command(tmp_path: Path) -> None:
    provider = AntigravityCLIProvider(
        options={
            "binary": "agy",
            "mode": "auto",
            "sandbox": True,
            "extra_args": ["--verbose"],
        }
    )
    assert provider.normalize_model("neon") == "gemini-4-neon"
    assert provider.normalize_model("Gemini 4 Carbon") == "gemini-4-carbon"
    assert provider.normalize_model("helium") == "gemini-helium"
    assert provider.normalize_model("orchestrator") == "gemini-pro-orchestrator"
    assert provider.normalize_model("claude-opus-5.5") == "claude-opus-5.5"

    assert provider.normalize_effort("extra") == "xhigh"
    assert provider.normalize_effort("HIGH") == "high"
    with pytest.raises(ValueError, match="Unsupported Antigravity effort"):
        provider.normalize_effort("turbo")

    issue = GitHubIssue(number=12, title="Add widget", body="## Acceptance Criteria\n- [ ] Works")
    pr = PullRequestInfo(number=101, title="PR", head_branch="factory/issue-12-add-widget")
    settings = resolve_uat_settings(
        factory_uat=ExternalUATConfig(enabled=True, model="neon", effort="high", timeout_seconds=300),
        target_config=TargetRepoConfig(),
        issue_metadata=parse_issue_metadata(issue),
        worktree_path=tmp_path,
    )
    prompt = build_uat_prompt(
        repo_name="owner/repo",
        issue=issue,
        metadata=parse_issue_metadata(issue),
        pr=pr,
        changed_files=["app.py"],
        diff_text="+print('ok')",
        target_config=TargetRepoConfig(),
        skill=None,
    )
    req = ExternalUATRequest(
        repo_name="owner/repo",
        worktree_path=tmp_path,
        issue=issue,
        metadata=parse_issue_metadata(issue),
        pr=pr,
        settings=settings,
        prompt=prompt,
    )
    schema_path = tmp_path / "schema.json"
    cmd, model, effort = provider.build_command(req, schema_path=schema_path)
    assert model == "gemini-4-neon"
    assert effort == "high"
    assert cmd[:6] == ["agy", "-p", prompt, "--output-format", "json", "--json-schema"]
    assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "gemini-4-neon"
    assert "--effort" in cmd and cmd[cmd.index("--effort") + 1] == "high"
    assert "--mode" in cmd and cmd[cmd.index("--mode") + 1] == "auto"
    assert "--sandbox" in cmd
    assert "--print-timeout" in cmd and cmd[cmd.index("--print-timeout") + 1] == "300s"
    assert "--verbose" in cmd

    # Orchestrator and effort-suffixed models omit standalone --effort
    req.settings.model = "orchestrator"
    cmd_orch, model_orch, _ = provider.build_command(req, schema_path=schema_path)
    assert model_orch == "gemini-pro-orchestrator"
    assert "--effort" not in cmd_orch

    req.settings.model = "gemini-4-neon-xhigh"
    cmd_sfx, _, _ = provider.build_command(req, schema_path=schema_path)
    assert "--effort" not in cmd_sfx


def test_antigravity_provider_run_and_stdout_parsing(tmp_path: Path) -> None:
    provider = AntigravityCLIProvider()
    envelope = {
        "conversation_id": "conv-123",
        "status": "COMPLETED",
        "response": "Approved.",
        "structured_output": {
            "decision": "approve",
            "summary": "All criteria verified.",
            "feedback": "",
            "criteria_results": [{"criterion": "Works", "passed": True, "evidence": "pytest ok"}],
            "findings": [],
            "checks_run": ["pytest -q"],
            "confidence": "high",
        },
        "usage": {
            "input_tokens": 1200,
            "cached_input_tokens": 300,
            "output_tokens": 250,
            "cost_usd": 0.012,
        },
        "duration_seconds": 4.2,
        "num_turns": 2,
    }
    issue = GitHubIssue(number=7, title="Test", body="")
    pr = PullRequestInfo(number=77, title="PR", head_branch="factory/issue-7-test")
    req = ExternalUATRequest(
        repo_name="owner/repo",
        worktree_path=tmp_path,
        issue=issue,
        metadata=ParsedIssueMetadata(),
        pr=pr,
        settings=resolve_uat_settings(
            factory_uat=ExternalUATConfig(enabled=True),
            target_config=TargetRepoConfig(),
            issue_metadata=ParsedIssueMetadata(),
            worktree_path=tmp_path,
        ),
        prompt="Review PR",
    )

    fake_proc = subprocess.CompletedProcess(
        args=["agy"], returncode=0, stdout=json.dumps(envelope), stderr=""
    )
    with (
        patch("vibefab.uat.antigravity.shutil.which", return_value="/usr/local/bin/agy"),
        patch("vibefab.uat.antigravity.subprocess.run", return_value=fake_proc) as mock_run,
    ):
        result = provider.run_uat(req)

    assert mock_run.call_args.kwargs["cwd"] == str(tmp_path)
    assert result.verdict.decision == "approve"
    assert result.conversation_id == "conv-123"
    assert result.usage.prompt_tokens == 1200
    assert result.usage.cached_tokens == 300
    assert result.usage.completion_tokens == 250
    assert result.usage.estimated_cost_usd == pytest.approx(0.012)

    # Error envelope raises UATProviderError
    err_envelope = {"status": "ERROR", "error": "Unknown model"}
    with pytest.raises(UATProviderError, match="Unknown model"):
        provider.parse_stdout(json.dumps(err_envelope), "", 1)


def test_custom_command_provider_and_registry_extensibility(tmp_path: Path) -> None:
    # Verify custom Python provider registration in UATProviderRegistry
    class CustomDummyProvider(ExternalUATProvider):
        name = "custom-dummy"
        default_model = "dummy-1"
        default_effort = "medium"

        def is_available(self) -> tuple[bool, str]:
            return True, "dummy"

        def run_uat(self, request: ExternalUATRequest, *, on_event: Any = None) -> ExternalUATRunResult:
            del on_event
            return ExternalUATRunResult(
                verdict=ExternalUATVerdict(decision="approve", summary="dummy ok"),
                provider=self.name,
                model=self.normalize_model(request.settings.model),
                effort=self.normalize_effort(request.settings.effort),
            )

    registry = UATProviderRegistry()
    registry.register("custom-dummy", CustomDummyProvider, aliases=("cd",))
    inst = registry.create("cd")
    assert isinstance(inst, CustomDummyProvider)

    # Verify CustomCommandUATProvider runs a real local CLI process with template placeholders
    script = (
        "import json, sys; "
        "model, effort, pr = sys.argv[1], sys.argv[2], sys.argv[3]; "
        "print(json.dumps({'decision': 'approve', 'summary': f'{model}/{effort}/PR#{pr}', "
        "'feedback': '', 'criteria_results': [], 'findings': []}))"
    )
    cmd_provider = CustomCommandUATProvider(
        options={"command": [sys.executable, "-c", script, "{model}", "{effort}", "{pr_number}"]}
    )
    ok, _ = cmd_provider.is_available()
    assert ok is True

    issue = GitHubIssue(number=3, title="Demo", body="")
    pr = PullRequestInfo(number=33, title="PR", head_branch="factory/issue-3-demo")
    req = ExternalUATRequest(
        repo_name="owner/repo",
        worktree_path=tmp_path,
        issue=issue,
        metadata=ParsedIssueMetadata(),
        pr=pr,
        settings=resolve_uat_settings(
            factory_uat=ExternalUATConfig(enabled=True, provider="command", model="my-m", effort="low"),
            target_config=TargetRepoConfig(),
            issue_metadata=ParsedIssueMetadata(),
            worktree_path=tmp_path,
        ),
        prompt="Inspect",
    )
    res = cmd_provider.run_uat(req)
    assert res.verdict.decision == "approve"
    assert res.verdict.summary == "my-m/low/PR#33"

    # Also test markdown-fenced JSON extraction fallback
    fenced = 'Here is my verdict:\n```json\n{"decision": "request_changes", "summary": "Missing test", "feedback": "Add test"}\n```'
    extracted = extract_verdict_from_text(fenced)
    assert extracted.decision == "request_changes"
    assert extracted.feedback == "Add test"


# ---------------------------------------------------------------------------
# 4. Full pipeline inline UAT, rework loop, escalation, and standalone run_uat
# ---------------------------------------------------------------------------


def _make_happy_gateway() -> ScriptedGateway:
    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        del messages, idx
        if role == RoleName.PRODUCT_OWNER:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Implement subtract",
                    "acceptance_criteria": ["subtract(a, b) returns a - b"],
                    "out_of_scope": [],
                }
            )
        if role == RoleName.ARCHITECT:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Add subtract function and test",
                    "files_to_modify": ["calculator.py", "test_calculator.py"],
                    "test_plan": ["pytest -q"],
                    "risk_surfaces": [],
                }
            )
        if role == RoleName.DEVELOPER:
            return json_response(
                {
                    "summary": "Implemented subtract",
                    "files_changed": ["calculator.py"],
                    "conflicts_resolved": False,
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.QA_TESTER:
            return json_response({"decision": "pass", "summary": "All tests pass"})
        if role == RoleName.CODE_REVIEWER:
            return json_response({"decision": "approve", "summary": "Clean diff", "findings": []})
        return json_response(
            {
                "decision": "accept",
                "summary": "Internal UAT passed",
                "criteria_results": [
                    {"criterion": "subtract(a, b) returns a - b", "passed": True, "evidence": "ok"}
                ],
                "feedback": "",
            }
        )

    return ScriptedGateway(handler)


def test_inline_external_uat_approve_merges_and_unblocks_dependent(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    _, seed = disposable_repo
    # Add convention UAT skill to target repo
    skill_dir = seed / ".agents" / "skills" / "factory-uat"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: factory-uat\ndescription: Repo UAT\n---\nVerify pytest.\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=str(seed), check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=t@local", "commit", "-m", "add uat skill"],
        cwd=str(seed),
        check=True,
    )
    subprocess.run(["git", "push", "origin", "main"], cwd=str(seed), check=True)

    factory_config.external_uat.enabled = True
    factory_config.external_uat.run_inline = True
    factory_config.external_uat.auto_merge = True

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=1,
        title="Add subtract",
        body=(
            "<!-- factory-meta\n"
            "uat_model: neon\n"
            "uat_effort: xhigh\n"
            "-->\n\n"
            "## Acceptance Criteria\n- [ ] subtract(a, b) returns a - b\n"
        ),
        labels=[StatusLabel.READY.value, "priority:P0"],
    )
    github.create_issue(
        number=2,
        title="Add multiply (depends on #1)",
        body="<!-- factory-meta\ndepends_on: [#1]\n-->\n",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    mock_uat = MockExternalUATProvider(options={"decision": "approve"})
    orch = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=_make_happy_gateway(),
        uat_provider=mock_uat,
    )

    summary = orch.run_next()
    assert summary is not None
    assert summary.issue_number == 1
    assert summary.final_status == StatusLabel.DONE
    assert summary.pr_number is not None

    # Verify issue override propagated to provider request + convention skill discovered
    assert len(mock_uat.calls) == 1
    req = mock_uat.calls[0]
    assert req.settings.model == "neon"
    assert req.settings.effort == "xhigh"
    assert req.settings.skill is not None
    assert req.settings.skill.name == "factory-uat"
    assert req.settings.skill.source == "convention"

    # PR merged, issue #1 closed, PR comment posted, issue #2 now eligible!
    assert github._prs[summary.pr_number].state == "merged"
    assert any(UAT_APPROVAL_MARKER in c.body for c in github._prs[summary.pr_number].comments)
    assert github.get_issue(1).state == "closed"
    assert github.get_issue(1).has_label(StatusLabel.DONE.value)

    queue = orch.queue_status()
    assert [w.issue.number for w in queue.ready_eligible] == [2]

    # Audit trail contains RoleName.EXTERNAL_UAT
    events = orch.audit.get_role_events(summary.run_id)
    assert any(ev["role"] == RoleName.EXTERNAL_UAT.value and ev["decision"] == "approve" for ev in events)


def test_inline_external_uat_request_changes_triggers_rework_then_merges(
    factory_config: FactoryConfig,
) -> None:
    factory_config.external_uat.enabled = True
    factory_config.external_uat.run_inline = True
    factory_config.external_uat.max_uat_rounds = 2
    factory_config.router.local_auto_merge_enabled = False

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=1,
        title="Add subtract",
        body="## Acceptance Criteria\n- [ ] subtract(a, b) returns a - b\n",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    call_count = 0

    def uat_handler(req: ExternalUATRequest) -> ExternalUATVerdict:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return ExternalUATVerdict(
                decision="request_changes",
                summary="Missing negative number edge-case test.",
                feedback="Please add a unit test for subtract(-2, -5) == 3.",
                criteria_results=[
                    UATCriterionCheck(
                        criterion="subtract(a, b) returns a - b",
                        passed=False,
                        evidence="No negative number test",
                    )
                ],
                findings=[
                    UATFinding(
                        severity="major",
                        file="test_calculator.py",
                        line=5,
                        message="Missing negative number test",
                        suggestion="Add test_subtract_negative",
                    )
                ],
            )
        return ExternalUATVerdict(
            decision="approve",
            summary="Edge-case test added and all checks pass.",
            criteria_results=[
                UATCriterionCheck(
                    criterion="subtract(a, b) returns a - b",
                    passed=True,
                    evidence="Verified in test_calculator.py",
                )
            ],
        )

    mock_uat = MockExternalUATProvider(handler=uat_handler)
    orch = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=_make_happy_gateway(),
        uat_provider=mock_uat,
    )

    # First run: external UAT rejects -> status:changes-requested, PR stays open with feedback
    run1 = orch.run_next()
    assert run1 is not None
    assert run1.final_status == StatusLabel.CHANGES_REQUESTED
    assert github.get_issue(1).state == "open"
    assert github.get_issue(1).has_label(StatusLabel.CHANGES_REQUESTED.value)
    assert run1.pr_number is not None
    assert github._prs[run1.pr_number].state == "open"
    assert any(UAT_REJECTION_MARKER in c.body for c in github._prs[run1.pr_number].comments)

    # Second run: scheduler preempts changes-requested -> reworks -> external UAT approves & merges!
    run2 = orch.run_next()
    assert run2 is not None
    assert run2.is_rework is True
    assert run2.final_status == StatusLabel.DONE
    assert github._prs[run1.pr_number].state == "merged"
    assert github.get_issue(1).state == "closed"


def test_external_uat_escalates_after_max_uat_rounds_and_handles_provider_error(
    factory_config: FactoryConfig,
) -> None:
    factory_config.external_uat.enabled = True
    factory_config.external_uat.run_inline = True
    factory_config.external_uat.max_uat_rounds = 1
    factory_config.router.local_auto_merge_enabled = False

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=1,
        title="Add subtract",
        body="## Acceptance Criteria\n- [ ] Works\n",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    always_reject = MockExternalUATProvider(
        options={"decision": "request_changes", "feedback": "Still broken"}
    )
    orch = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=_make_happy_gateway(),
        uat_provider=always_reject,
    )

    # Round 1 -> changes-requested
    r1 = orch.run_next()
    assert r1 is not None
    assert r1.final_status == StatusLabel.CHANGES_REQUESTED
    # Round 2 -> exceeds max_uat_rounds (1) -> needs-human!
    r2 = orch.run_next()
    assert r2 is not None
    assert r2.final_status == StatusLabel.NEEDS_HUMAN
    assert github.get_issue(1).has_label(StatusLabel.NEEDS_HUMAN.value)

    # Provider error test -> falls back to leave_ready_for_uat safely (never merges)
    class FailingProvider(ExternalUATProvider):
        name = "failing"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_uat(self, request: ExternalUATRequest, *, on_event: Any = None) -> ExternalUATRunResult:
            del request, on_event
            raise UATProviderError("agy auth expired")

    github.create_issue(
        number=2,
        title="Second issue",
        body="## Acceptance Criteria\n- [ ] Works\n",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )
    orch_err = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=_make_happy_gateway(),
        uat_provider=FailingProvider(),
    )
    r_err = orch_err.run_issue(2)
    assert r_err.final_status == StatusLabel.READY_FOR_UAT
    assert "agy auth expired" in r_err.reason
    assert r_err.pr_number is not None
    assert github._prs[r_err.pr_number].state == "open"


def test_standalone_run_uat_and_daemon_pickup_of_ready_for_uat(
    factory_config: FactoryConfig,
) -> None:
    # Step 1: Run pipeline with external UAT disabled -> stops at status:ready-for-uat
    factory_config.external_uat.enabled = False
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=1,
        title="Add subtract",
        body="## Acceptance Criteria\n- [ ] Works\n",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )
    orch_build = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=_make_happy_gateway(),
    )
    build_res = orch_build.run_next()
    assert build_res is not None
    assert build_res.final_status == StatusLabel.READY_FOR_UAT
    assert build_res.pr_number is not None

    # Step 2: Enable external UAT in daemon mode -> run_next picks up status:ready-for-uat and merges!
    factory_config.external_uat.enabled = True
    factory_config.external_uat.run_in_daemon = True
    mock_uat = MockExternalUATProvider(options={"decision": "approve"})
    orch_uat = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=_make_happy_gateway(),
        uat_provider=mock_uat,
    )
    uat_res = orch_uat.run_next()
    assert uat_res is not None
    assert uat_res.run_id.startswith("uat-1-")
    assert uat_res.final_status == StatusLabel.DONE
    assert github._prs[build_res.pr_number].state == "merged"
    assert github.get_issue(1).state == "closed"


# ---------------------------------------------------------------------------
# 5. UI API endpoints for external UAT
# ---------------------------------------------------------------------------


def test_ui_api_exposes_external_uat_overview_and_run_uat_action() -> None:
    runtime = create_demo_runtime()
    try:
        app = create_app(runtime)
        client = TestClient(app)

        ov = client.get("/api/overview").json()
        assert "external_uat" in ov
        assert ov["external_uat"]["provider"] == "antigravity"
        assert ov["external_uat"]["model"] == "gemini-4-neon"
        assert ov["external_uat"]["effort"] == "high"
        assert "antigravity" in ov["external_uat"]["available_providers"]

        # Issue #3 in demo mode has an open PR
        detail = client.get("/api/issues/3").json()
        assert detail["existing_pr"] is not None

        resp = client.post(
            "/api/actions/run-uat",
            json={"issue_number": 3, "model": "neon", "effort": "high"},
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["started"] is True
        assert payload["mode"] == "external_uat"

        # Wait for demo UAT worker to finish
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            state = client.get("/api/overview").json()["runtime"]
            if state["worker_state"] == "idle":
                break
            time.sleep(0.05)

        updated_detail = client.get("/api/issues/3").json()
        assert updated_detail["state"] == "closed"
    finally:
        runtime.close()


def test_convergence_aware_merge_rounds_grants_bonus_when_findings_shrink_and_stops_on_stagnation(
    factory_config: FactoryConfig,
    tmp_path: Path,
) -> None:
    """Strictly shrinking Merge gate findings grant bounded convergence bonus rounds,
    while stagnant/repeated findings or the bonus ceiling escalate cleanly to needs-human."""
    from vibefab.audit import AuditStore
    from vibefab.config import TargetRepoConfig
    from vibefab.models import ParsedIssueMetadata
    from vibefab.uat.executor import execute_external_uat, extract_prior_uat_finding_counts
    from vibefab.uat.models import (
        UAT_COMMENT_MARKER,
        UAT_REJECTION_MARKER,
        ExternalUATVerdict,
        UATFinding,
    )
    from vibefab.workspace import WorkspaceHandle

    factory_config.external_uat.enabled = True
    factory_config.external_uat.max_uat_rounds = 1
    factory_config.external_uat.convergence_bonus_rounds = 2
    factory_config.router.local_auto_merge_enabled = False

    github = InMemoryGitHubControlPlane("sandbox/veil")
    github.create_issue(
        number=39,
        title="Client pin verification",
        body="## Acceptance Criteria\n- [ ] Works\n",
        labels=[StatusLabel.READY_FOR_MERGE.value],
    )
    pr = github.open_or_update_pr(
        head_branch="vibefab/issue-39",
        base_branch="main",
        title="Fix #39",
        body="Closes #39",
    )
    # Seed a legacy Round-1 PR comment (no HTML findings marker, only #### Findings bullets: 5 findings)
    github.add_pr_comment(
        pr.number,
        f"{UAT_COMMENT_MARKER}\n{UAT_REJECTION_MARKER}\n### External UAT Verdict — **CHANGES REQUESTED**\n\n"
        "#### Findings\n"
        "- **[critical]** `a.rs:1`: f1\n"
        "- **[major]** `a.rs:2`: f2\n"
        "- **[major]** `a.rs:3`: f3\n"
        "- **[major]** `a.rs:4`: f4\n"
        "- **[minor]** `a.rs:5`: f5\n",
    )
    assert extract_prior_uat_finding_counts(github.get_issue(39), github.find_open_pr_for_issue(39)) == [5]

    finding_counts = [2, 1, 1]  # 5 -> 2 (bonus 1/2), 2 -> 1 (bonus 2/2), 1 -> 1 (stagnant -> needs-human)

    class _ShrinkingProvider(ExternalUATProvider):
        name = "shrinking"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_uat(
            self,
            request: ExternalUATRequest,
            *,
            on_event: Any = None,
        ) -> ExternalUATRunResult:
            del request, on_event
            n = finding_counts.pop(0)
            findings = [
                UATFinding(severity="major", file="pre_decrypt.rs", line=i + 1, message=f"bug {i + 1}")
                for i in range(n)
            ]
            return ExternalUATRunResult(
                provider="mock",
                model="mock-helium",
                effort="medium",
                verdict=ExternalUATVerdict(
                    decision="request_changes",
                    summary=f"{n} finding(s) remaining",
                    findings=findings,
                    feedback="Fix remaining items.",
                ),
            )

    class _FakeWS:
        def get_diff(self, _h: Any, against_base: bool = True) -> str:
            return "diff --git a/pre_decrypt.rs b/pre_decrypt.rs\n+fn ok() {}\n"

        def get_changed_files(self, _h: Any, against_base: bool = True) -> list[str]:
            return ["pre_decrypt.rs"]

        def get_head_sha(self, _h: Any) -> str:
            return "abc123"

    audit = AuditStore(db_path=tmp_path / "audit.db", artifacts_dir=tmp_path / "runs")
    handle = WorkspaceHandle(
        issue_number=39,
        worktree_path=tmp_path,
        branch_name="vibefab/issue-39",
        base_branch="main",
    )
    provider = _ShrinkingProvider()
    target_cfg = TargetRepoConfig(stack="rust")

    def _run_round() -> Any:
        cur_issue = github.get_issue(39)
        cur_pr = github.find_open_pr_for_issue(39)
        assert cur_pr is not None
        return execute_external_uat(
            config=factory_config,
            target_config=target_cfg,
            github=github,
            workspace=_FakeWS(),  # type: ignore[arg-type]
            handle=handle,
            audit=audit,
            run_id="run-conv",
            iteration=1,
            issue=cur_issue,
            metadata=ParsedIssueMetadata(),
            pr=cur_pr,
            provider_override=provider,
        )

    # Round 2: 5 -> 2 findings (strictly shrinking, exceeds base 1 but within +2 bonus) -> continues!
    out2 = _run_round()
    assert out2.final_status == StatusLabel.CHANGES_REQUESTED
    assert "Findings reduced (5 -> 2)" in out2.reason

    # Round 3: 2 -> 1 finding (strictly shrinking, bonus 2/2) -> continues!
    out3 = _run_round()
    assert out3.final_status == StatusLabel.CHANGES_REQUESTED
    assert "Findings reduced (2 -> 1)" in out3.reason

    # Round 4: 1 -> 1 finding (stagnant AND exceeds ceiling) -> escalates to needs-human!
    out4 = _run_round()
    assert out4.final_status == StatusLabel.NEEDS_HUMAN
    assert "Exceeded max external UAT rework rounds" in out4.reason
