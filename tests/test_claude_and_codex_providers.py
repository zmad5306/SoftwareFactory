"""Comprehensive unit and subprocess integration tests for Claude Code CLI and OpenAI Codex CLI providers."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vibefab.cli import app as cli_app
from vibefab.config import (
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_MODEL,
    ExternalUATConfig,
    FactoryConfig,
    FallbackConfig,
    RefinementConfig,
    RescopeConfig,
    TargetRepoConfig,
)
from vibefab.frontier import (
    ClaudeFrontierProvider,
    CodexFrontierProvider,
    FrontierProviderError,
    FrontierTurnRequest,
    default_frontier_registry,
    normalize_codex_output_schema,
)
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.issue_parser import parse_issue_metadata
from vibefab.models import GitHubIssue, PullRequestInfo
from vibefab.refinement import RefinementEngine, RefinementStore
from vibefab.refinement.models import (
    DoRAuditReport,
    GrillTurnResponse,
    GroundingReport,
    LessonHarvestReport,
    RefinementDraft,
    RefinementPlan,
)
from vibefab.rescope import (
    ClaudeRescopeProvider,
    CodexRescopeProvider,
    RescopeRequest,
    ResolvedRescopeSettings,
    create_default_rescope_registry,
    resolve_rescope_settings,
)
from vibefab.uat import (
    ClaudeCLIProvider,
    CodexCLIProvider,
    ExternalUATRequest,
    UATProviderError,
    build_uat_prompt,
    default_uat_registry,
    resolve_uat_settings,
)
from vibefab.unblock import FallbackUnblockError, run_fallback_unblock


def _write_exec_script(path: Path, body: str) -> Path:
    """Write an executable Python shim script to `path`."""
    script = f"#!{sys.executable}\n{body}"
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


# ---------------------------------------------------------------------------
# 1. Config & provider-aware default model resolution
# ---------------------------------------------------------------------------


def test_config_provider_aware_defaults_and_options() -> None:
    uat_claude = ExternalUATConfig(provider="claude")
    assert uat_claude.model == DEFAULT_CLAUDE_MODEL == "opus"
    assert uat_claude.provider_options("claude")["binary"] == "claude"
    assert uat_claude.provider_options("claude-code")["binary"] == "claude"

    uat_codex = ExternalUATConfig(provider="codex")
    assert uat_codex.model == DEFAULT_CODEX_MODEL == "default"
    assert uat_codex.provider_options("codex")["binary"] == "codex"
    assert uat_codex.provider_options("codex")["sandbox"] == "workspace-write"

    rescope_codex = RescopeConfig(provider="codex")
    assert rescope_codex.model == "default"
    assert rescope_codex.provider_options("codex")["sandbox"] == "read-only"

    refine_claude = RefinementConfig(provider="claude")
    assert refine_claude.model == "opus"
    assert refine_claude.provider_options("claude")["stream_json"] is True
    assert refine_claude.provider_options("claude")["resume_sessions"] is True

    refine_codex = RefinementConfig(provider="codex")
    assert refine_codex.model == "default"
    assert refine_codex.provider_options("codex")["sandbox"] == "read-only"
    assert refine_codex.provider_options("codex")["stream_json"] is True

    fb_claude = FallbackConfig(provider="claude")
    assert fb_claude.model == "opus"
    fb_codex = FallbackConfig(provider="codex", model="gpt-5.4")
    assert fb_codex.model == "gpt-5.4"


def test_cli_provider_override_resolves_provider_default_model(tmp_path: Path) -> None:
    cfg = FactoryConfig(target_repo="owner/repo")
    issue = GitHubIssue(number=7, title="Fix parser", body="- [ ] passes")
    meta = parse_issue_metadata(issue)

    uat_claude = resolve_uat_settings(
        factory_uat=cfg.external_uat,
        target_config=TargetRepoConfig(),
        issue_metadata=meta,
        worktree_path=tmp_path,
        cli_provider="claude",
    )
    assert uat_claude.provider == "claude"
    assert uat_claude.model == "opus"

    uat_codex = resolve_uat_settings(
        factory_uat=cfg.external_uat,
        target_config=TargetRepoConfig(),
        issue_metadata=meta,
        worktree_path=tmp_path,
        cli_provider="codex",
    )
    assert uat_codex.provider == "codex"
    assert uat_codex.model == "default"

    rescope_claude = resolve_rescope_settings(cfg, tmp_path, cli_provider="claude")
    assert rescope_claude.model == "opus"

    rescope_codex = resolve_rescope_settings(cfg, tmp_path, cli_provider="codex")
    assert rescope_codex.model == "default"

    store = RefinementStore(db_path=tmp_path / "refine.sqlite")
    engine = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=lambda: InMemoryGitHubControlPlane("owner/repo"),
    )
    s_claude = engine.create_session(title="Test Claude", provider="claude")
    assert s_claude.provider == "claude"
    assert s_claude.model == "opus"

    s_codex = engine.create_session(title="Test Codex", provider="codex")
    assert s_codex.provider == "codex"
    assert s_codex.model == "default"


# ---------------------------------------------------------------------------
# 2. Frontier providers (Claude & Codex): registry, commands, live streaming
# ---------------------------------------------------------------------------


def test_frontier_registry_and_claude_codex_command_building(tmp_path: Path) -> None:
    assert default_frontier_registry.list_providers() == [
        "antigravity",
        "claude",
        "codex",
        "command",
        "mock",
    ]
    assert isinstance(default_frontier_registry.create("claude"), ClaudeFrontierProvider)
    assert isinstance(default_frontier_registry.create("claude-code"), ClaudeFrontierProvider)
    assert isinstance(default_frontier_registry.create("codex"), CodexFrontierProvider)
    assert isinstance(default_frontier_registry.create("codex-cli"), CodexFrontierProvider)

    claude = ClaudeFrontierProvider(
        {
            "binary": "claude",
            "stream_json": True,
            "resume_sessions": True,
            "permission_mode": "dontAsk",
            "allowed_tools": ["Read", "Grep"],
            "disallowed_tools": ["Write"],
            "max_turns": 10,
            "max_budget_usd": 1.5,
            "bare": True,
            "agent": "reviewer",
            "extra_args": ["--no-session-persistence"],
        }
    )
    assert claude.normalize_model("claude-sonnet") == "sonnet"
    assert claude.normalize_model("claude-opus-4-8") == "claude-opus-4-8"
    assert claude.normalize_effort("extra-high") == "xhigh"
    with pytest.raises(ValueError, match="Unsupported Claude effort"):
        claude.normalize_effort("ludicrous")

    req = FrontierTurnRequest(
        prompt="Ground this repository",
        worktree_path=tmp_path,
        model="sonnet",
        effort="high",
        json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        session_id="sess-claude-1",
    )
    cmd, model, effort = claude.build_command(req)
    assert model == "sonnet"
    assert effort == "high"
    assert cmd[0:3] == ["claude", "-p", "Ground this repository"]
    assert "--output-format" in cmd and "stream-json" in cmd
    assert "--verbose" in cmd
    assert "--json-schema" in cmd
    schema_arg = cmd[cmd.index("--json-schema") + 1]
    assert json.loads(schema_arg)["type"] == "object"
    assert "--resume" in cmd and "sess-claude-1" in cmd
    assert "--model" in cmd and "sonnet" in cmd
    assert "--effort" in cmd and "high" in cmd
    assert "--permission-mode" in cmd and "dontAsk" in cmd
    assert "--allowedTools" in cmd and "Read,Grep" in cmd
    assert "--disallowedTools" in cmd and "Write" in cmd
    assert "--max-turns" in cmd and "10" in cmd
    assert "--max-budget-usd" in cmd and "1.5" in cmd
    assert "--bare" in cmd
    assert "--agent" in cmd and "reviewer" in cmd
    assert "--no-session-persistence" in cmd

    codex = CodexFrontierProvider(
        {
            "binary": "codex",
            "sandbox": "read-only",
            "skip_git_repo_check": True,
            "approval_policy": "never",
            "extra_args": ["--color", "never"],
        }
    )
    assert codex.normalize_model("auto") == "default"
    assert codex.normalize_model("gpt-5.4") == "gpt-5.4"
    assert codex.normalize_effort("max") == "xhigh"
    assert codex.normalize_effort("minimal") == "minimal"
    with pytest.raises(ValueError, match="Unsupported Codex effort"):
        codex.normalize_effort("turbo")

    fresh_req = FrontierTurnRequest(
        prompt="Ground this repository",
        worktree_path=tmp_path,
        model="default",
        effort="max",
        read_only=True,
    )
    schema_p = tmp_path / "schema.json"
    last_p = tmp_path / "last.txt"
    fresh_cmd, c_model, c_effort = codex.build_command(
        fresh_req, schema_path=schema_p, output_last_message_path=last_p
    )
    assert c_model == "default"
    assert c_effort == "xhigh"
    assert fresh_cmd[0:2] == ["codex", "exec"]
    assert "--model" not in fresh_cmd
    assert "--json" in fresh_cmd
    assert 'model_reasoning_effort="xhigh"' in fresh_cmd
    assert 'approval_policy="never"' in fresh_cmd
    assert "--sandbox" in fresh_cmd and "read-only" in fresh_cmd
    assert "--output-schema" in fresh_cmd and str(schema_p) in fresh_cmd
    assert "-o" in fresh_cmd and str(last_p) in fresh_cmd
    assert "--skip-git-repo-check" in fresh_cmd
    assert fresh_cmd[-1] == "-"

    resume_req = FrontierTurnRequest(
        prompt="Follow-up turn",
        worktree_path=tmp_path,
        model="gpt-5.4",
        effort="high",
        session_id="thread-xyz-99",
    )
    resume_cmd, r_model, _ = codex.build_command(
        resume_req, schema_path=schema_p, output_last_message_path=last_p
    )
    assert r_model == "gpt-5.4"
    assert resume_cmd[0:3] == ["codex", "exec", "resume"]
    assert "--model" in resume_cmd and "gpt-5.4" in resume_cmd
    assert "--sandbox" not in resume_cmd
    assert "--output-schema" not in resume_cmd
    assert resume_cmd[-2:] == ["thread-xyz-99", "-"]


def test_claude_frontier_subprocess_stream_json_and_errors(tmp_path: Path) -> None:
    fake_claude = _write_exec_script(
        tmp_path / "fake-claude",
        """
import json, sys
args = sys.argv[1:]
assert "-p" in args
assert "--output-format" in args and "stream-json" in args
assert "--verbose" in args
assert "--json-schema" in args
print(json.dumps({"type": "system", "subtype": "init", "session_id": "claude-sess-42"}), flush=True)
print(json.dumps({
    "type": "assistant",
    "message": {
        "content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": "src/app.py"}}
        ]
    }
}), flush=True)
print(json.dumps({
    "type": "user",
    "message": {"content": [{"type": "tool_result", "tool_use_id": "1", "content": "ok"}]}
}), flush=True)
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": "claude-sess-42",
    "structured_output": {"summary": "Grounded via Claude", "modules": ["src/app.py"]},
    "total_cost_usd": 0.042,
    "usage": {
        "input_tokens": 1000,
        "cache_creation_input_tokens": 200,
        "cache_read_input_tokens": 500,
        "output_tokens": 300,
    },
}), flush=True)
""",
    )

    provider = ClaudeFrontierProvider({"binary": str(fake_claude), "stream_json": True})
    assert provider.is_available()[0] is True

    events: list[dict[str, object]] = []
    res = provider.run_turn(
        FrontierTurnRequest(
            prompt="Inspect repo",
            worktree_path=tmp_path,
            model="opus",
            effort="high",
            json_schema={"type": "object"},
            required_keys=("summary", "modules"),
            stage="grounding",
        ),
        on_event=events.append,
    )
    assert res.provider == "claude"
    assert res.model == "opus"
    assert res.conversation_id == "claude-sess-42"
    assert res.payload == {"summary": "Grounded via Claude", "modules": ["src/app.py"]}
    assert res.usage.prompt_tokens == 1700
    assert res.usage.cached_tokens == 500
    assert res.usage.completion_tokens == 300
    assert res.usage.uncached_tokens == 1500
    assert res.usage.estimated_cost_usd == pytest.approx(0.042)
    assert "<prompt>" in res.command
    assert "<schema>" in res.command
    assert any(e.get("type") == "frontier_activity" and "Read" in str(e.get("label")) for e in events)

    # Error envelope should raise FrontierProviderError.
    failing_claude = _write_exec_script(
        tmp_path / "fake-claude-err",
        """
import json
print(json.dumps({
    "type": "result",
    "subtype": "error_during_execution",
    "is_error": True,
    "result": "API rate limit exceeded",
}))
""",
    )
    err_provider = ClaudeFrontierProvider({"binary": str(failing_claude), "stream_json": False})
    with pytest.raises(FrontierProviderError, match="API rate limit exceeded"):
        err_provider.run_turn(
            FrontierTurnRequest(prompt="test", worktree_path=tmp_path, model="opus")
        )


def test_codex_frontier_subprocess_jsonl_and_errors(tmp_path: Path) -> None:
    fake_codex = _write_exec_script(
        tmp_path / "fake-codex",
        """
import json, sys
from pathlib import Path
args = sys.argv[1:]
assert args[0] == "exec"
assert "--json" in args
assert args[-1] == "-"
prompt = sys.stdin.read()
assert "Inspect repo" in prompt
out_idx = args.index("-o")
out_path = Path(args[out_idx + 1])
payload = {"summary": "Grounded via Codex", "modules": ["src/main.rs"]}
out_path.write_text(json.dumps(payload), encoding="utf-8")
print(json.dumps({"type": "thread.started", "thread_id": "codex-thread-77"}), flush=True)
print(json.dumps({"type": "turn.started"}), flush=True)
print(json.dumps({
    "type": "item.started",
    "item": {"id": "item_1", "type": "command_execution", "command": "git status", "status": "in_progress"}
}), flush=True)
print(json.dumps({
    "type": "item.completed",
    "item": {"id": "item_1", "type": "command_execution", "command": "git status", "exit_code": 0, "status": "completed"}
}), flush=True)
print(json.dumps({
    "type": "item.completed",
    "item": {"id": "item_2", "type": "agent_message", "text": json.dumps(payload)}
}), flush=True)
print(json.dumps({
    "type": "turn.completed",
    "usage": {"input_tokens": 2400, "cached_input_tokens": 900, "output_tokens": 410}
}), flush=True)
""",
    )

    provider = CodexFrontierProvider({"binary": str(fake_codex), "stream_json": True})
    assert provider.is_available()[0] is True

    events: list[dict[str, object]] = []
    res = provider.run_turn(
        FrontierTurnRequest(
            prompt="Inspect repo",
            worktree_path=tmp_path,
            model="default",
            effort="high",
            json_schema={"type": "object"},
            required_keys=("summary", "modules"),
            stage="grounding",
        ),
        on_event=events.append,
    )
    assert res.provider == "codex"
    assert res.model == "default"
    assert res.conversation_id == "codex-thread-77"
    assert res.payload == {"summary": "Grounded via Codex", "modules": ["src/main.rs"]}
    assert res.usage.prompt_tokens == 2400
    assert res.usage.cached_tokens == 900
    assert res.usage.completion_tokens == 410
    assert res.usage.uncached_tokens == 1910
    assert any(
        e.get("type") == "frontier_activity" and "git status" in str(e.get("label"))
        for e in events
    )

    failing_codex = _write_exec_script(
        tmp_path / "fake-codex-err",
        """
import json, sys
print(json.dumps({"type": "turn.failed", "error": {"message": "Not inside a trusted directory"}}))
sys.exit(1)
""",
    )
    err_provider = CodexFrontierProvider({"binary": str(failing_codex)})
    with pytest.raises(FrontierProviderError, match="Not inside a trusted directory"):
        err_provider.run_turn(FrontierTurnRequest(prompt="test", worktree_path=tmp_path))


# ---------------------------------------------------------------------------
# 3. Merge Gate / External UAT providers (Claude & Codex)
# ---------------------------------------------------------------------------


def test_uat_registry_and_claude_codex_subprocess_execution(tmp_path: Path) -> None:
    assert default_uat_registry.list_providers() == [
        "antigravity",
        "claude",
        "codex",
        "command",
        "mock",
    ]
    assert isinstance(default_uat_registry.create("claude-code"), ClaudeCLIProvider)
    assert isinstance(default_uat_registry.create("codex-cli"), CodexCLIProvider)

    issue = GitHubIssue(number=15, title="Add healthcheck", body="## Acceptance Criteria\n- [ ] /health returns 200")
    pr = PullRequestInfo(number=55, title="Add healthcheck", head_branch="factory/issue-15")
    meta = parse_issue_metadata(issue)
    target_cfg = TargetRepoConfig()
    prompt = build_uat_prompt(
        repo_name="owner/repo",
        issue=issue,
        metadata=meta,
        pr=pr,
        changed_files=["src/server.py"],
        diff_text="+def health(): return 200\n",
        target_config=target_cfg,
        skill=None,
    )

    fake_claude = _write_exec_script(
        tmp_path / "fake-claude-uat",
        """
import json, sys
assert "--output-format" in sys.argv and "json" in sys.argv
assert "--json-schema" in sys.argv
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": "uat-claude-1",
    "total_cost_usd": 0.03,
    "usage": {"input_tokens": 900, "cache_read_input_tokens": 100, "output_tokens": 150},
    "structured_output": {
        "decision": "approve",
        "summary": "All criteria verified by Claude.",
        "feedback": "",
        "criteria_results": [{"criterion": "/health returns 200", "passed": True, "evidence": "pytest ok"}],
        "findings": [],
        "checks_run": ["pytest -q"],
        "confidence": "high",
    },
}))
""",
    )
    claude_settings = resolve_uat_settings(
        factory_uat=ExternalUATConfig(enabled=True, provider="claude"),
        target_config=target_cfg,
        issue_metadata=meta,
        worktree_path=tmp_path,
    )
    claude_req = ExternalUATRequest(
        repo_name="owner/repo",
        worktree_path=tmp_path,
        issue=issue,
        metadata=meta,
        pr=pr,
        diff_text="+def health(): return 200\n",
        changed_files=["src/server.py"],
        target_config=target_cfg,
        settings=claude_settings,
        prompt=prompt,
    )
    claude_res = ClaudeCLIProvider({"binary": str(fake_claude)}).run_uat(claude_req)
    assert claude_res.provider == "claude"
    assert claude_res.model == "opus"
    assert claude_res.verdict.decision == "approve"
    assert claude_res.conversation_id == "uat-claude-1"
    assert claude_res.usage.estimated_cost_usd == pytest.approx(0.03)

    fake_codex = _write_exec_script(
        tmp_path / "fake-codex-uat",
        """
import json, sys
from pathlib import Path
args = sys.argv[1:]
assert args[0] == "exec"
assert "--output-schema" in args
assert "--sandbox" in args and "workspace-write" in args
_ = sys.stdin.read()
out_path = Path(args[args.index("-o") + 1])
verdict = {
    "decision": "request_changes",
    "summary": "Missing 503 test.",
    "feedback": "Add a unit test for unhealthy state.",
    "criteria_results": [{"criterion": "/health returns 200", "passed": False, "evidence": "Missing edge test"}],
    "findings": [{"severity": "major", "file": "src/server.py", "line": 10, "message": "No failure test"}],
    "checks_run": ["pytest -q"],
    "confidence": "high",
}
out_path.write_text(json.dumps(verdict), encoding="utf-8")
print(json.dumps({"type": "thread.started", "thread_id": "uat-codex-9"}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1100, "cached_input_tokens": 200, "output_tokens": 180}}))
""",
    )
    codex_settings = resolve_uat_settings(
        factory_uat=ExternalUATConfig(enabled=True, provider="codex"),
        target_config=target_cfg,
        issue_metadata=meta,
        worktree_path=tmp_path,
    )
    codex_req = claude_req.model_copy(update={"settings": codex_settings})
    codex_res = CodexCLIProvider({"binary": str(fake_codex)}).run_uat(codex_req)
    assert codex_res.provider == "codex"
    assert codex_res.model == "default"
    assert codex_res.verdict.decision == "request_changes"
    assert codex_res.conversation_id == "uat-codex-9"
    assert codex_res.usage.prompt_tokens == 1100
    assert codex_res.usage.cached_tokens == 200

    # Verify error handling surfaces UATProviderError cleanly.
    bad_claude = _write_exec_script(
        tmp_path / "fake-claude-uat-err",
        'import json, sys; print(json.dumps({"is_error": True, "result": "auth expired"})); sys.exit(1)\n',
    )
    with pytest.raises(UATProviderError, match="auth expired"):
        ClaudeCLIProvider({"binary": str(bad_claude)}).run_uat(claude_req)


# ---------------------------------------------------------------------------
# 4. Rescope providers (Claude & Codex)
# ---------------------------------------------------------------------------


def test_rescope_registry_and_claude_codex_subprocess_execution(tmp_path: Path) -> None:
    reg = create_default_rescope_registry()
    assert reg.list_providers() == ["antigravity", "claude", "codex", "command", "mock"]
    assert isinstance(reg.create("claude"), ClaudeRescopeProvider)
    assert isinstance(reg.create("codex"), CodexRescopeProvider)

    gh = InMemoryGitHubControlPlane("owner/repo")
    issue = gh.create_issue(title="Mega feature", body="Does too much")
    meta = parse_issue_metadata(issue)

    plan_payload = {
        "decision": "split",
        "rationale": "Split into 2 atomic stories",
        "children": [
            {"key": "c1", "title": "[Story] Core", "summary": "Core logic"},
            {"key": "c2", "title": "[Story] CLI", "summary": "CLI wiring", "depends_on_keys": ["c1"]},
        ],
        "terminal_keys": ["c2"],
        "confidence": "high",
    }

    fake_claude = _write_exec_script(
        tmp_path / "fake-claude-rescope",
        f"""
import json
print(json.dumps({{
    "type": "result",
    "is_error": False,
    "structured_output": {json.dumps(plan_payload)},
    "usage": {{"input_tokens": 400, "output_tokens": 120}},
    "total_cost_usd": 0.015,
}}))
""",
    )
    req_claude = RescopeRequest(
        repo_name="owner/repo",
        worktree_path=tmp_path,
        issue=issue,
        metadata=meta,
        scope_issues=["Too big"],
        suggested_splits=[],
        prompt="Split this issue",
        settings=ResolvedRescopeSettings(provider="claude", model="opus", effort="high"),
    )
    res_claude = ClaudeRescopeProvider({"binary": str(fake_claude)}).run_rescope(req_claude)
    assert res_claude.provider == "claude"
    assert res_claude.plan.decision == "split"
    assert [c.key for c in res_claude.plan.children] == ["c1", "c2"]
    assert res_claude.usage.estimated_cost_usd == pytest.approx(0.015)

    fake_codex = _write_exec_script(
        tmp_path / "fake-codex-rescope",
        f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
assert "--sandbox" in args and "read-only" in args
_ = sys.stdin.read()
Path(args[args.index("-o") + 1]).write_text({json.dumps(json.dumps(plan_payload))}, encoding="utf-8")
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 500, "output_tokens": 140}}}}))
""",
    )
    req_codex = RescopeRequest(
        repo_name="owner/repo",
        worktree_path=tmp_path,
        issue=issue,
        metadata=meta,
        scope_issues=["Too big"],
        suggested_splits=[],
        prompt="Split this issue",
        settings=ResolvedRescopeSettings(provider="codex", model="default", effort="high"),
    )
    res_codex = CodexRescopeProvider({"binary": str(fake_codex)}).run_rescope(req_codex)
    assert res_codex.provider == "codex"
    assert res_codex.plan.decision == "split"
    assert len(res_codex.plan.children) == 2
    assert res_codex.usage.prompt_tokens == 500


# ---------------------------------------------------------------------------
# 5. Fallback Unblock (Claude & Codex)
# ---------------------------------------------------------------------------


def test_fallback_unblock_claude_and_codex_subprocess_execution(tmp_path: Path) -> None:
    issue = GitHubIssue(number=21, title="Fix build", body="Tests fail on edge case")
    target_cfg = TargetRepoConfig()

    fake_claude = _write_exec_script(
        tmp_path / "fake-claude-unblock",
        """
import json, sys
from pathlib import Path
assert "--permission-mode" in sys.argv and "acceptEdits" in sys.argv
Path("fixed_by_claude.txt").write_text("ok", encoding="utf-8")
print(json.dumps({
    "type": "result",
    "is_error": False,
    "result": "Fixed null check in parser and verified tests.",
    "total_cost_usd": 0.025,
    "usage": {"input_tokens": 800, "output_tokens": 200},
}))
""",
    )
    fb_claude = FallbackConfig(
        enabled=True,
        provider="claude-code",
        providers={"claude": {"binary": str(fake_claude)}},
    )
    res_claude = run_fallback_unblock(
        config=fb_claude,
        issue=issue,
        po_output=None,
        architect_output=None,
        target_config=target_cfg,
        worktree_path=tmp_path,
        stall_reason="3 failed retries",
        rework_feedback="AssertionError in test_parser",
    )
    assert res_claude.provider == "claude"
    assert res_claude.model == "opus"
    assert "Fixed null check" in res_claude.summary
    assert res_claude.usage.estimated_cost_usd == pytest.approx(0.025)
    assert (tmp_path / "fixed_by_claude.txt").read_text(encoding="utf-8") == "ok"

    fake_codex = _write_exec_script(
        tmp_path / "fake-codex-unblock",
        """
import json, sys
from pathlib import Path
args = sys.argv[1:]
assert args[0] == "exec"
assert "--sandbox" in args and "workspace-write" in args
prompt = sys.stdin.read()
assert "AssertionError" in prompt
Path("fixed_by_codex.txt").write_text("ok", encoding="utf-8")
Path(args[args.index("-o") + 1]).write_text("Fixed off-by-one bug and verified pytest.", encoding="utf-8")
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 950, "cached_input_tokens": 150, "output_tokens": 210}}))
""",
    )
    fb_codex = FallbackConfig(
        enabled=True,
        provider="codex",
        providers={"codex": {"binary": str(fake_codex)}},
    )
    res_codex = run_fallback_unblock(
        config=fb_codex,
        issue=issue,
        po_output=None,
        architect_output=None,
        target_config=target_cfg,
        worktree_path=tmp_path,
        stall_reason="stagnation",
        rework_feedback="AssertionError in test_parser",
    )
    assert res_codex.provider == "codex"
    assert res_codex.model == "default"
    assert "off-by-one" in res_codex.summary
    assert res_codex.usage.prompt_tokens == 950
    assert (tmp_path / "fixed_by_codex.txt").read_text(encoding="utf-8") == "ok"

    # Unknown provider lists all supported providers including claude and codex.
    with pytest.raises(FallbackUnblockError, match="antigravity, claude, codex, command, mock"):
        run_fallback_unblock(
            config=FallbackConfig(enabled=True, provider="unknown-cli"),
            issue=issue,
            po_output=None,
            architect_output=None,
            target_config=target_cfg,
            worktree_path=tmp_path,
            stall_reason="stall",
            rework_feedback="",
        )


# ---------------------------------------------------------------------------
# 6. CLI `--list-providers` smoke tests
# ---------------------------------------------------------------------------


def test_cli_list_providers_includes_claude_and_codex() -> None:
    from vibefab.audit import classify_role_event

    assert classify_role_event("build", "claude/opus (high)") == ("frontier", "fallback_unblock")
    assert classify_role_event("build", "codex/default (high)") == ("frontier", "fallback_unblock")
    assert classify_role_event("merge", "claude/opus (high)") == ("frontier", "merge")
    assert classify_role_event("merge", "codex/default (high)") == ("frontier", "merge")

    runner = CliRunner()
    for cmd_args in (
        ["merge", "--list-providers"],
        ["rescope", "--list-providers"],
        ["refine", "--list-providers"],
    ):
        result = runner.invoke(cli_app, cmd_args, env={**os.environ, "COLUMNS": "200"})
        assert result.exit_code == 0, f"{cmd_args} failed: {result.output}"
        assert "antigravity" in result.output
        assert "claude" in result.output
        assert "codex" in result.output


# ---------------------------------------------------------------------------
# 7. Codex strict JSON Schema normalization (Issue #71)
# ---------------------------------------------------------------------------


def _assert_openai_strict_schema(node: dict[str, object], path: str = "root") -> None:
    """Assert that a JSON Schema satisfies OpenAI Structured Outputs (`strict: true`) rules."""
    assert isinstance(node, dict), f"{path}: expected dict"
    assert "default" not in node, f"{path}: default keyword must be stripped"
    assert "allOf" not in node, f"{path}: allOf must be unwrapped"
    assert "oneOf" not in node, f"{path}: oneOf is unsupported in strict mode"

    if "$ref" in node:
        assert set(node.keys()) == {"$ref"}, f"{path}: $ref cannot have sibling keys: {set(node)}"
        return

    for defs_key in ("$defs", "definitions"):
        defs = node.get(defs_key)
        if isinstance(defs, dict):
            for def_name, def_schema in defs.items():
                assert isinstance(def_schema, dict)
                _assert_openai_strict_schema(def_schema, f"{path}.{defs_key}.{def_name}")

    any_of = node.get("anyOf")
    if isinstance(any_of, list):
        for idx, variant in enumerate(any_of):
            assert isinstance(variant, dict)
            _assert_openai_strict_schema(variant, f"{path}.anyOf[{idx}]")

    items = node.get("items")
    if isinstance(items, dict):
        _assert_openai_strict_schema(items, f"{path}.items")

    typ = node.get("type")
    is_obj = (
        typ == "object"
        or (isinstance(typ, list) and "object" in typ)
        or "properties" in node
        or "additionalProperties" in node
    )
    if is_obj:
        assert node.get("additionalProperties") is False, (
            f"{path}: additionalProperties must be False, got {node.get('additionalProperties')!r}"
        )
        props = node.get("properties")
        assert isinstance(props, dict), f"{path}: object missing properties dict"
        req = node.get("required")
        assert isinstance(req, list), f"{path}: object missing required list"
        assert set(req) == set(props.keys()), (
            f"{path}: required {req!r} must include every property {list(props.keys())!r}"
        )
        for prop_name, prop_schema in props.items():
            assert isinstance(prop_schema, dict)
            _assert_openai_strict_schema(prop_schema, f"{path}.properties.{prop_name}")


def test_normalize_codex_output_schema_nested_arrays_optionals_and_immutability() -> None:
    raw = {
        "$defs": {
            "Tag": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "default": {"type": "string", "default": "fallback"},
                },
                "required": ["name"],
            },
            "Meta": {
                "type": "object",
                "properties": {
                    "owner": {
                        "anyOf": [{"type": "string"}, {"type": "null"}],
                        "default": None,
                    }
                },
            },
        },
        "type": "object",
        "properties": {
            "title": {"type": "string", "default": "Untitled"},
            "nullable_count": {"type": ["integer", "null"], "default": None},
            "tags": {
                "type": "array",
                "items": {"$ref": "#/$defs/Tag", "default": {"name": "a"}},
            },
            "nested_inline": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "flag": {"type": "boolean", "default": False},
                            },
                        },
                    },
                    "maybe_obj": {
                        "anyOf": [
                            {
                                "type": "object",
                                "properties": {"note": {"type": "string", "default": ""}},
                            },
                            {"type": "null"},
                        ],
                        "default": None,
                    },
                },
            },
            "meta_with_desc": {
                "$ref": "#/$defs/Meta",
                "description": "Metadata with sibling description",
            },
            "wrapped_allof": {
                "allOf": [{"$ref": "#/$defs/Meta"}],
                "description": "Single-entry allOf wrapper",
            },
        },
        "required": ["title"],
    }
    snapshot = json.dumps(raw, sort_keys=True)

    normalized = normalize_codex_output_schema(raw)
    # Input schema must never be mutated.
    assert json.dumps(raw, sort_keys=True) == snapshot
    assert normalized is not None
    assert normalized["type"] == "object"
    _assert_openai_strict_schema(normalized)

    # Property literally named "default" must survive while its JSON Schema `default` keyword is removed.
    tag_def = normalized["$defs"]["Tag"]
    assert "default" in tag_def["properties"]
    assert "default" in tag_def["required"]
    assert "default" not in tag_def["properties"]["default"]

    # Nullable types are preserved in both `type: [..., "null"]` and `anyOf` forms.
    assert normalized["properties"]["nullable_count"] == {"type": ["integer", "null"]}
    maybe_obj = normalized["properties"]["nested_inline"]["properties"]["maybe_obj"]
    assert any(v == {"type": "null"} for v in maybe_obj["anyOf"])

    # `$ref` with only `default` stripped stays a clean `$ref`; `$ref` with sibling description is unwrapped.
    assert normalized["properties"]["tags"]["items"] == {"$ref": "#/$defs/Tag"}
    meta_desc = normalized["properties"]["meta_with_desc"]
    assert "$ref" not in meta_desc
    assert meta_desc["description"] == "Metadata with sibling description"
    assert meta_desc["additionalProperties"] is False
    assert meta_desc["required"] == ["owner"]

    # Single-entry `allOf` is unwrapped cleanly.
    wrapped = normalized["properties"]["wrapped_allof"]
    assert "allOf" not in wrapped
    assert wrapped["additionalProperties"] is False
    assert wrapped["required"] == ["owner"]


def test_normalize_codex_output_schema_open_ended_dicts_and_closed_empty_objects() -> None:
    # Open-ended dictionaries cannot be strictly constrained without forcing `{}`; return None deliberately.
    assert normalize_codex_output_schema({"type": "object"}) is None
    assert normalize_codex_output_schema({"type": "object", "additionalProperties": True}) is None
    assert (
        normalize_codex_output_schema(
            {
                "type": "object",
                "properties": {
                    "env": {"type": "object", "additionalProperties": {"type": "string"}},
                },
            }
        )
        is None
    )
    assert (
        normalize_codex_output_schema(
            {
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "additionalProperties": True,
            }
        )
        is None
    )
    assert (
        normalize_codex_output_schema(
            {
                "type": "object",
                "properties": {
                    "dynamic": {"type": "object", "patternProperties": {"^x-": {"type": "string"}}},
                },
            }
        )
        is None
    )
    assert normalize_codex_output_schema({"type": "array", "items": {"type": "string"}}) is None

    # GroundingReport contains `verification_commands: dict[str, str]` (open-ended dictionary).
    assert normalize_codex_output_schema(GroundingReport.model_json_schema()) is None

    # Explicitly closed empty objects ARE valid strict schemas.
    empty_props = normalize_codex_output_schema({"type": "object", "properties": {}})
    assert empty_props == {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    closed_empty = normalize_codex_output_schema({"type": "object", "additionalProperties": False})
    assert closed_empty == {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }


def test_normalize_codex_output_schema_covers_all_closed_vibefab_schemas() -> None:
    from vibefab.rescope.models import RescopePlan
    from vibefab.skills import onboarding_interview_json_schema, onboarding_output_json_schema
    from vibefab.uat.models import uat_verdict_json_schema

    for name, raw in (
        ("RefinementDraft", RefinementDraft.model_json_schema()),
        ("DoRAuditReport", DoRAuditReport.model_json_schema()),
        ("GrillTurnResponse", GrillTurnResponse.model_json_schema()),
        ("RefinementPlan", RefinementPlan.model_json_schema()),
        ("LessonHarvestReport", LessonHarvestReport.model_json_schema()),
        ("RescopePlan", RescopePlan.model_json_schema()),
        ("UATVerdict", uat_verdict_json_schema()),
        ("OnboardingInterview", onboarding_interview_json_schema()),
        ("OnboardingOutput", onboarding_output_json_schema()),
    ):
        normalized = normalize_codex_output_schema(raw)
        assert normalized is not None, f"{name} should normalize to a strict Codex schema"
        assert normalized["type"] == "object", f"{name} root must be object"
        _assert_openai_strict_schema(normalized, name)


def test_codex_refinement_fresh_slice_dor_audit_and_grounding_regression(tmp_path: Path) -> None:
    """Reproduce Issue #71 end-to-end: fresh slice, cold DoR audit, and open-dict grounding on Codex."""
    repo = tmp_path / "sample-repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")

    capture_log = tmp_path / "codex_invocations.jsonl"
    fake_codex = _write_exec_script(
        tmp_path / "fake-codex-strict",
        f"""
import json, sys
from pathlib import Path

LOG_PATH = Path({json.dumps(str(capture_log))})

def validate_strict(node, path="root"):
    if not isinstance(node, dict):
        raise ValueError(f"{{path}}: not object")
    if "default" in node:
        raise ValueError(f"{{path}}: default is not permitted")
    if "$ref" in node:
        if set(node.keys()) != {{"$ref"}}:
            raise ValueError(f"{{path}}: $ref cannot have siblings {{sorted(node.keys())}}")
        return
    for dk in ("$defs", "definitions"):
        if isinstance(node.get(dk), dict):
            for k, v in node[dk].items():
                validate_strict(v, f"{{path}}.{{dk}}.{{k}}")
    if isinstance(node.get("anyOf"), list):
        for i, v in enumerate(node["anyOf"]):
            validate_strict(v, f"{{path}}.anyOf[{{i}}]")
    if isinstance(node.get("items"), dict):
        validate_strict(node["items"], f"{{path}}.items")
    typ = node.get("type")
    is_obj = typ == "object" or (isinstance(typ, list) and "object" in typ) or "properties" in node
    if is_obj:
        if node.get("additionalProperties") is not False:
            raise ValueError(
                f"Invalid schema for response_format 'codex_output_schema': "
                f"In context={{path}}, 'additionalProperties' is required to be supplied and to be false when strict is true."
            )
        props = node.get("properties")
        if not isinstance(props, dict):
            raise ValueError(f"{{path}}: missing properties")
        req = node.get("required")
        if not isinstance(req, list) or set(req) != set(props.keys()):
            missing = sorted(set(props.keys()) - set(req or []))
            raise ValueError(
                f"Invalid schema for response_format 'codex_output_schema': "
                f"In context={{path}}, 'required' must include every key in properties. Missing {{missing}}"
            )
        for k, v in props.items():
            validate_strict(v, f"{{path}}.properties.{{k}}")

args = sys.argv[1:]
prompt = sys.stdin.read()
has_schema = "--output-schema" in args
schema_title = None
if has_schema:
    schema_path = Path(args[args.index("--output-schema") + 1])
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    schema_title = schema.get("title")
    try:
        if schema.get("type") != "object":
            raise ValueError("root type must be object")
        validate_strict(schema)
    except ValueError as exc:
        print(json.dumps({{"type": "turn.failed", "error": {{"message": str(exc)}}}}), flush=True)
        sys.exit(1)

with LOG_PATH.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"has_schema": has_schema, "schema_title": schema_title, "args": args}}) + "\\n")

if schema_title == "RefinementDraft":
    payload = {{
        "epic": {{
            "create_epic": False,
            "title": "Fix Codex schema",
            "summary": "Normalize structured schema for Codex",
            "milestone": "",
            "labels": ["epic"],
            "adr_reference": "",
        }},
        "stories": [
            {{
                "key": "S1",
                "title": "[Story] Normalize Codex strict output schema",
                "layer": "Core",
                "wave": 1,
                "parallel_lane": "Main",
                "depends_on_keys": [],
                "depends_on_issues": [],
                "reserved_sequence": "",
                "priority": "P1",
                "labels": ["story"],
                "merge_model": None,
                "merge_effort": None,
                "estimated_scope": "Small",
                "problem_goal": "Ensure Codex receives OpenAI strict-mode schemas.",
                "target_modules": ["src/app.py"],
                "contract_spec": "normalize_codex_output_schema returns strict dict or None.",
                "invariants": ["Do not mutate caller schema."],
                "non_goals": ["Do not modify Claude provider."],
                "frozen_boundaries": ["pyproject.toml"],
                "adversarial_edge_cases": [
                    "Open-ended dict omits --output-schema",
                    "Nullable union preserved",
                    "Defaulted fields listed in required",
                ],
                "acceptance_criteria": ["pytest -q passes"],
                "verification_commands": ["pytest -q"],
            }}
        ],
        "rationale": "Single focused story.",
    }}
elif schema_title == "DoRAuditReport":
    payload = {{
        "overall_passed": True,
        "failing_gate_count": 0,
        "warning_gate_count": 0,
        "stories": [
            {{
                "story_key": "S1",
                "passed": True,
                "gates": [
                    {{
                        "gate_id": gid,
                        "status": "pass",
                        "source": "auditor",
                        "evidence": "Verified",
                        "fix_hint": "",
                    }}
                    for gid in range(1, 11)
                ],
            }}
        ],
        "sanitization": {{"passed": True, "findings": []}},
        "summary": "All 10 gates pass.",
        "auditor_model": "default",
    }}
else:
    # GroundingReport (open-ended verification_commands dict -> --output-schema deliberately omitted)
    payload = {{
        "base_sha": "abc123",
        "detected_stack": "python",
        "discovered_agent_files": [],
        "overlay_skill": None,
        "factory_yml_found": False,
        "candidate_modules": [{{"path": "src/app.py", "role": "entry", "pattern_notes": "", "exists_on_main": True}}],
        "sequence_counters": [],
        "open_pr_collisions": [],
        "frozen_boundaries": [],
        "verification_commands": {{"lint": "ruff check .", "test": "pytest -q"}},
        "adr_assessment": {{"recommended": False, "reasons": [], "suggested_adr_path": ""}},
        "summary": "Grounded python repo.",
    }}

out_path = Path(args[args.index("-o") + 1])
out_path.write_text(json.dumps(payload), encoding="utf-8")
print(json.dumps({{"type": "thread.started", "thread_id": "codex-thread-issue71"}}), flush=True)
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 120, "output_tokens": 60}}}}), flush=True)
""",
    )

    gh = InMemoryGitHubControlPlane("owner/sample-repo")
    src_issue = gh.create_issue(
        title="Codex refinement fails on fresh slice",
        body="Normalize schema for strict mode.",
    )
    cfg = FactoryConfig(
        target_repo="owner/sample-repo",
        repos_dir=tmp_path,
        state_dir=tmp_path / "state",
        refinement=RefinementConfig(
            provider="codex",
            model="default",
            effort="high",
            providers={"codex": {"binary": str(fake_codex), "sandbox": "read-only"}},
        ),
    )
    store = RefinementStore(tmp_path / "refinement.sqlite3")
    engine = RefinementEngine(config=cfg, store=store, github_provider=lambda: gh)

    # 1. Fresh existing-issue session -> story slicing WITHOUT prior Codex conversation.
    slice_session = engine.create_session(
        title=src_issue.title,
        raw_input=src_issue.body,
        mode="existing_issue",
        source_issue_number=src_issue.number,
        provider="codex",
    )
    assert slice_session.frontier_conversation_id == ""
    sliced = engine.run_slice(slice_session.id)
    assert sliced.draft is not None
    assert len(sliced.draft.stories) == 1
    assert sliced.draft.stories[0].key == "S1"
    assert sliced.draft.stories[0].merge_model is None
    assert sliced.frontier_conversation_id == "codex-thread-issue71"

    # 2. Cold readiness audit (always runs without resume_session -> passes --output-schema).
    audited = engine.run_dor_audit(slice_session.id)
    assert audited.dor_report is not None
    assert len(audited.dor_report.stories) == 1
    assert audited.dor_report.stories[0].story_key == "S1"

    # 3. Fresh grounding session (GroundingReport has open-ended `verification_commands: dict[str, str]`).
    ground_session = engine.create_session(
        title="Ground repo with Codex",
        raw_input="Check verification commands",
        mode="idea",
        provider="codex",
    )
    grounded = engine.run_grounding(ground_session.id, grounding_mode="frontier")
    assert grounded.grounding is not None
    assert grounded.grounding.verification_commands == {"lint": "ruff check .", "test": "pytest -q"}

    records = [
        json.loads(line)
        for line in capture_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 3
    assert records[0]["has_schema"] is True and records[0]["schema_title"] == "RefinementDraft"
    assert records[1]["has_schema"] is True and records[1]["schema_title"] == "DoRAuditReport"
    assert records[2]["has_schema"] is False


def test_codex_uat_and_rescope_normalize_schema_while_claude_remains_unmodified(tmp_path: Path) -> None:
    """Codex UAT & Rescope emit strict schemas; Claude still receives the original schema untouched."""
    # Verify Claude frontier provider keeps original schema (e.g. without injecting additionalProperties).
    original_schema = RefinementDraft.model_json_schema()
    assert "additionalProperties" not in original_schema
    claude_cmd, _, _ = ClaudeFrontierProvider({"binary": "claude"}).build_command(
        FrontierTurnRequest(
            prompt="Slice",
            worktree_path=tmp_path,
            json_schema=original_schema,
        )
    )
    claude_schema_arg = json.loads(claude_cmd[claude_cmd.index("--json-schema") + 1])
    assert claude_schema_arg == original_schema
    assert "additionalProperties" not in claude_schema_arg

    # Verify Codex UAT writes strict schema with every property (including checks_run, confidence, line) required.
    captured_uat_schema = tmp_path / "uat_schema_seen.json"
    fake_codex_uat = _write_exec_script(
        tmp_path / "fake-codex-uat-schema",
        f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_text(encoding="utf-8"))
Path({json.dumps(str(captured_uat_schema))}).write_text(json.dumps(schema), encoding="utf-8")
_ = sys.stdin.read()
verdict = {{
    "decision": "approve",
    "summary": "Looks good",
    "feedback": "",
    "criteria_results": [],
    "findings": [],
    "checks_run": ["pytest -q"],
    "confidence": "high",
}}
Path(args[args.index("-o") + 1]).write_text(json.dumps(verdict), encoding="utf-8")
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 10, "output_tokens": 5}}}}))
""",
    )
    issue = GitHubIssue(number=71, title="Strict schema", body="## Acceptance Criteria\n- [ ] works")
    pr = PullRequestInfo(number=72, title="Fix schema", head_branch="fix/codex-schema")
    meta = parse_issue_metadata(issue)
    target_cfg = TargetRepoConfig()
    uat_req = ExternalUATRequest(
        repo_name="owner/repo",
        worktree_path=tmp_path,
        issue=issue,
        metadata=meta,
        pr=pr,
        diff_text="+pass\n",
        changed_files=["src/vibefab/frontier/codex.py"],
        target_config=target_cfg,
        settings=resolve_uat_settings(
            factory_uat=ExternalUATConfig(enabled=True, provider="codex"),
            target_config=target_cfg,
            issue_metadata=meta,
            worktree_path=tmp_path,
        ),
        prompt="review",
    )
    uat_res = CodexCLIProvider({"binary": str(fake_codex_uat)}).run_uat(uat_req)
    assert uat_res.verdict.decision == "approve"
    seen_uat = json.loads(captured_uat_schema.read_text(encoding="utf-8"))
    _assert_openai_strict_schema(seen_uat, "UATVerdict")
    assert {"checks_run", "confidence"}.issubset(set(seen_uat["required"]))
    assert "line" in seen_uat["properties"]["findings"]["items"]["required"]

    # Verify Codex Rescope writes strict schema for RescopePlan.
    captured_rescope_schema = tmp_path / "rescope_schema_seen.json"
    fake_codex_rescope = _write_exec_script(
        tmp_path / "fake-codex-rescope-schema",
        f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_text(encoding="utf-8"))
Path({json.dumps(str(captured_rescope_schema))}).write_text(json.dumps(schema), encoding="utf-8")
_ = sys.stdin.read()
plan = {{
    "decision": "keep_as_is",
    "rationale": "Already atomic",
    "children": [],
    "terminal_keys": [],
    "confidence": "high",
}}
Path(args[args.index("-o") + 1]).write_text(json.dumps(plan), encoding="utf-8")
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 10, "output_tokens": 5}}}}))
""",
    )
    rescope_req = RescopeRequest(
        repo_name="owner/repo",
        worktree_path=tmp_path,
        issue=issue,
        metadata=meta,
        scope_issues=[],
        suggested_splits=[],
        prompt="check scope",
        settings=ResolvedRescopeSettings(provider="codex", model="default", effort="high"),
    )
    rescope_res = CodexRescopeProvider({"binary": str(fake_codex_rescope)}).run_rescope(rescope_req)
    assert rescope_res.plan.decision == "keep_as_is"
    seen_rescope = json.loads(captured_rescope_schema.read_text(encoding="utf-8"))
    _assert_openai_strict_schema(seen_rescope, "RescopePlan")

