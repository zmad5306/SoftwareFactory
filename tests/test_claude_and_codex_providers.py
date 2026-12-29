"""Comprehensive unit and subprocess integration tests for Claude Code CLI and OpenAI Codex CLI providers."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from software_factory.cli import app as cli_app
from software_factory.config import (
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_MODEL,
    ExternalUATConfig,
    FactoryConfig,
    FallbackConfig,
    GroomingConfig,
    RescopeConfig,
    TargetRepoConfig,
)
from software_factory.frontier import (
    ClaudeFrontierProvider,
    CodexFrontierProvider,
    FrontierProviderError,
    FrontierTurnRequest,
    default_frontier_registry,
)
from software_factory.github_client import InMemoryGitHubControlPlane
from software_factory.grooming import GroomingEngine, GroomingStore
from software_factory.issue_parser import parse_issue_metadata
from software_factory.models import GitHubIssue, PullRequestInfo
from software_factory.rescope import (
    ClaudeRescopeProvider,
    CodexRescopeProvider,
    RescopeRequest,
    ResolvedRescopeSettings,
    create_default_rescope_registry,
    resolve_rescope_settings,
)
from software_factory.uat import (
    ClaudeCLIProvider,
    CodexCLIProvider,
    ExternalUATRequest,
    UATProviderError,
    build_uat_prompt,
    default_uat_registry,
    resolve_uat_settings,
)
from software_factory.unblock import FallbackUnblockError, run_fallback_unblock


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

    groom_claude = GroomingConfig(provider="claude")
    assert groom_claude.model == "opus"
    assert groom_claude.provider_options("claude")["stream_json"] is True
    assert groom_claude.provider_options("claude")["resume_sessions"] is True

    groom_codex = GroomingConfig(provider="codex")
    assert groom_codex.model == "default"
    assert groom_codex.provider_options("codex")["sandbox"] == "read-only"
    assert groom_codex.provider_options("codex")["stream_json"] is True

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

    store = GroomingStore(db_path=tmp_path / "groom.sqlite")
    engine = GroomingEngine(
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
    from software_factory.audit import classify_role_event

    assert classify_role_event("build", "claude/opus (high)") == ("frontier", "fallback_unblock")
    assert classify_role_event("build", "codex/default (high)") == ("frontier", "fallback_unblock")
    assert classify_role_event("merge", "claude/opus (high)") == ("frontier", "merge")
    assert classify_role_event("merge", "codex/default (high)") == ("frontier", "merge")

    runner = CliRunner()
    for cmd_args in (
        ["merge", "--list-providers"],
        ["rescope", "--list-providers"],
        ["groom", "--list-providers"],
    ):
        result = runner.invoke(cli_app, cmd_args, env={**os.environ, "COLUMNS": "200"})
        assert result.exit_code == 0, f"{cmd_args} failed: {result.output}"
        assert "antigravity" in result.output
        assert "claude" in result.output
        assert "codex" in result.output
