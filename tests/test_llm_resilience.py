"""Tests for thinking-block stripping, JSON-repair retries, and greenfield stack detection."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from conftest import ScriptedGateway, json_response

from vibefab.config import GuardrailsConfig, ModelProfile, RoleModelConfig
from vibefab.llm import (
    LLMResponse,
    ToolCallRequest,
    _estimate_cost_usd,
    _format_tool_args_preview,
    parse_structured_output,
    run_bounded_tool_loop,
    run_structured_role_loop,
)
from vibefab.models import ProductOwnerOutput, RoleName
from vibefab.safety import CostBudgetTracker
from vibefab.tools import READ_ONLY_TOOLS, WRITE_EXEC_TOOLS, WorkspaceToolbox
from vibefab.workspace.base import WorkspaceHandle
from vibefab.workspace.git_worktree import GitWorktreeRunner


def test_parse_structured_output_strips_think_blocks() -> None:
    raw = (
        "<think>\nLet me analyze the issue {not: valid json} carefully.\n</think>\n"
        '{"decision": "proceed", "summary": "Ready to build", '
        '"acceptance_criteria": ["AC 1"], "out_of_scope": [], '
        '"blocked_reason": "", "missing_prerequisites": []}'
    )
    parsed = parse_structured_output(raw, ProductOwnerOutput)
    assert parsed.decision == "proceed"
    assert parsed.summary == "Ready to build"
    assert parsed.acceptance_criteria == ["AC 1"]


def test_run_structured_role_loop_repairs_invalid_json_once() -> None:
    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if idx == 0:
            return LLMResponse(content="I think we should proceed with this issue.")
        return json_response(
            {
                "decision": "proceed",
                "summary": "Repaired JSON",
                "acceptance_criteria": ["Works"],
                "out_of_scope": [],
                "blocked_reason": "",
                "missing_prerequisites": [],
            }
        )

    gateway = ScriptedGateway(handler)
    budget = CostBudgetTracker(GuardrailsConfig())
    output, transcript, _usage = run_structured_role_loop(
        gateway=gateway,
        role=RoleName.PRODUCT_OWNER,
        model_config=RoleModelConfig(max_tool_steps=3),
        system_prompt="Return JSON.",
        user_prompt="Validate issue.",
        budget=budget,
        schema_cls=ProductOwnerOutput,
        max_parse_retries=1,
    )
    assert output.decision == "proceed"
    assert output.summary == "Repaired JSON"
    assert len(gateway.calls) == 2
    assert any("could not be parsed" in str(m.get("content", "")) for m in transcript)


def test_local_api_base_skips_cloud_cost_lookup_and_profile_merges_reasoning_effort() -> None:
    assert (
        _estimate_cost_usd(
            raw_response=None,
            api_base="http://192.168.254.247:11434/v1",
        )
        == 0.0
    )

    profile = ModelProfile(
        default=RoleModelConfig(
            model="openai/qwen4:latest",
            api_base="http://192.168.254.247:11434/v1",
            reasoning_effort="low",
            extra_body={"keep_alive": "15m"},
        ),
        roles={
            RoleName.ARCHITECT: {
                "reasoning_effort": "high",
                "extra_body": {"num_ctx": 65536},
            },
            RoleName.DEVELOPER: {
                "retry_reasoning_effort": "medium",
            },
        },
    )
    arch = profile.resolve_role(RoleName.ARCHITECT)
    dev = profile.resolve_role(RoleName.DEVELOPER)
    qa = profile.resolve_role(RoleName.QA_TESTER)
    assert arch.reasoning_effort == "high"
    assert arch.retry_reasoning_effort is None
    assert arch.extra_body == {"keep_alive": "15m", "num_ctx": 65536}
    assert dev.reasoning_effort == "low"
    assert dev.retry_reasoning_effort == "medium"
    assert dev.extra_body == {"keep_alive": "15m"}
    assert qa.reasoning_effort == "low"
    assert qa.retry_reasoning_effort is None


def test_tool_args_preview_puts_path_first() -> None:
    preview = _format_tool_args_preview("write_file", {"content": "x" * 500, "path": "src/lib.rs"})
    assert preview == "path='src/lib.rs', 500 bytes"


def test_toolbox_skips_target_and_ds_store_and_returns_relative_search_paths(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "lib.rs").write_text("pub fn veil_hello() {}\n", encoding="utf-8")
    (tmp_path / "target" / "debug").mkdir(parents=True)
    (tmp_path / "target" / "debug" / "junk.rs").write_text(
        "pub fn veil_hello() {}\n", encoding="utf-8"
    )
    (tmp_path / ".DS_Store").write_bytes(b"\x00\x01")
    (tmp_path / ".git").write_text("gitdir: /fake/worktree\n", encoding="utf-8")

    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=1, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    toolbox = WorkspaceToolbox(runner, handle, allowed_tools=READ_ONLY_TOOLS)

    files_out = toolbox.execute("list_files", {})
    assert "src/lib.rs" in files_out
    assert "target/" not in files_out
    assert ".DS_Store" not in files_out
    assert ".git" not in files_out.splitlines()

    search_out = toolbox.execute("search_code", {"pattern": "veil_hello"})
    assert "src/lib.rs:1:" in search_out
    assert "target/debug" not in search_out
    assert str(tmp_path) not in search_out


def test_worktree_run_command_respects_pipefail(tmp_path: Path) -> None:
    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=1, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    ev = runner.run_command(handle, "false | cat")
    assert ev.exit_code != 0


def test_loop_detector_and_final_turn_notice(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("hi\n", encoding="utf-8")
    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=1, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    toolbox = WorkspaceToolbox(runner, handle, allowed_tools=READ_ONLY_TOOLS)

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if idx < 3:
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id=f"c{idx}",
                        name="read_file",
                        arguments={"path": "hello.txt"},
                    )
                ]
            )
        return json_response({"ok": True})

    gateway = ScriptedGateway(handler)
    budget = CostBudgetTracker(GuardrailsConfig())
    _raw, transcript, _usage = run_bounded_tool_loop(
        gateway=gateway,
        role=RoleName.DEVELOPER,
        model_config=RoleModelConfig(max_tool_steps=4),
        system_prompt="Return JSON.",
        user_prompt="Inspect.",
        budget=budget,
        toolbox=toolbox,
    )
    assert any("[LOOP DETECTOR WARNING]" in str(m.get("content", "")) for m in transcript)
    assert any("[Final Turn Notice]" in str(m.get("content", "")) for m in transcript)


def test_run_bounded_tool_loop_recovers_from_empty_truncated_turn(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("hi\n", encoding="utf-8")
    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=1, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    toolbox = WorkspaceToolbox(runner, handle, allowed_tools=READ_ONLY_TOOLS)
    events: list[dict[str, Any]] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if idx == 0:
            # Simulate a thinking model hitting max_tokens inside reasoning and returning empty.
            return LLMResponse(
                content="",
                tool_calls=[],
                reasoning_content="long chain of thought...",
                finish_reason="length",
            )
        if idx == 1:
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="c1",
                        name="read_file",
                        arguments={"path": "hello.txt"},
                    )
                ]
            )
        return json_response(
            {
                "decision": "proceed",
                "summary": "Recovered after truncated turn",
                "acceptance_criteria": ["AC 1"],
                "out_of_scope": [],
                "blocked_reason": "",
                "missing_prerequisites": [],
            }
        )

    gateway = ScriptedGateway(handler)
    budget = CostBudgetTracker(GuardrailsConfig())
    output, transcript, _usage = run_structured_role_loop(
        gateway=gateway,
        role=RoleName.PRODUCT_OWNER,
        model_config=RoleModelConfig(max_tool_steps=6),
        system_prompt="Return JSON.",
        user_prompt="Validate.",
        budget=budget,
        schema_cls=ProductOwnerOutput,
        toolbox=toolbox,
        on_event=events.append,
    )
    assert output.decision == "proceed"
    assert output.summary == "Recovered after truncated turn"
    assert len(gateway.calls) == 3
    assert any(e.get("type") == "empty_turn_retry" for e in events)
    assert any("[Empty / Truncated Turn Recovery]" in str(m.get("content", "")) for m in transcript)


def test_json_repair_lowers_reasoning_effort_and_clear_empty_error() -> None:
    seen_efforts: list[str | None] = []

    class EffortRecordingGateway:
        def complete(
            self,
            role: RoleName,
            model_config: RoleModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            seen_efforts.append(model_config.reasoning_effort)
            if len(seen_efforts) == 1:
                return LLMResponse(content="not json")
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Fixed on low effort",
                    "acceptance_criteria": ["AC"],
                    "out_of_scope": [],
                    "blocked_reason": "",
                    "missing_prerequisites": [],
                }
            )

    budget = CostBudgetTracker(GuardrailsConfig())
    output, _transcript, _usage = run_structured_role_loop(
        gateway=EffortRecordingGateway(),
        role=RoleName.PRODUCT_OWNER,
        model_config=RoleModelConfig(max_tool_steps=2, reasoning_effort="high"),
        system_prompt="Return JSON.",
        user_prompt="Validate.",
        budget=budget,
        schema_cls=ProductOwnerOutput,
        max_parse_retries=1,
    )
    assert output.summary == "Fixed on low effort"
    assert seen_efforts == ["high", "low"]

    with pytest.raises(ValueError, match="empty response"):
        parse_structured_output("<think>only thought</think>", ProductOwnerOutput)


def test_toolbox_can_read_cargo_dep_cache_but_cannot_write_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    cargo_home = tmp_path / "cargo"
    index_dir = cargo_home / "registry" / "src" / "index.crates.io-test"
    # Populate an alphabetically earlier crate with >10 files to verify root listing
    # summarizes package directories instead of drowning later crates in recursive files.
    huge_crate = index_dir / "aaa-huge-0.1.0" / "src"
    huge_crate.mkdir(parents=True)
    for i in range(15):
        (huge_crate / f"mod_{i:02d}.rs").write_text("// filler\n", encoding="utf-8")

    crate_root = index_dir / "ml-kem-0.3.3"
    crate_src = crate_root / "src"
    crate_src.mkdir(parents=True)
    lib_rs = crate_src / "lib.rs"
    lib_rs.write_text("pub trait Encapsulate { fn encapsulate(&self); }\n", encoding="utf-8")
    monkeypatch.setenv("CARGO_HOME", str(cargo_home))

    runner = GitWorktreeRunner(clone_url=str(worktree), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=46, worktree_path=worktree, branch_name="b", base_branch="main"
    )
    toolbox = WorkspaceToolbox(runner, handle, allowed_tools=WRITE_EXEC_TOOLS)

    # Listing the cache root summarizes crate directories so later crates are visible even with small max_results.
    listed_root = toolbox.execute(
        "list_files", {"directory": "$CARGO_HOME/registry/src", "max_results": 5}
    )
    assert f"{crate_root.resolve()}/" in listed_root
    assert f"{(index_dir / 'aaa-huge-0.1.0').resolve()}/" in listed_root

    # Listing a specific crate directory recursively returns its source files.
    listed_crate = toolbox.execute("list_files", {"directory": str(crate_root)})
    assert str(lib_rs.resolve()) in listed_crate

    searched = toolbox.execute(
        "search_code",
        {"pattern": "Encapsulate", "path": "$CARGO_HOME/registry/src"},
    )
    assert "pub trait Encapsulate" in searched

    read_out = toolbox.execute("read_file", {"path": str(lib_rs)})
    assert "pub trait Encapsulate" in read_out

    write_out = toolbox.execute("write_file", {"path": str(lib_rs), "content": "hacked"})
    assert write_out.startswith("SAFETY_ERROR:")

    edit_out = toolbox.execute(
        "edit_file",
        {"path": str(lib_rs), "old_text": "Encapsulate", "new_text": "Hacked"},
    )
    assert edit_out.startswith("SAFETY_ERROR:")


def test_transient_midstream_xml_tool_error_retries_with_temp_nudge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import vibefab.llm as llm_mod

    monkeypatch.setattr(llm_mod, "_TRANSIENT_RETRY_DELAYS", (0.0, 0.0, 0.0))

    class MidStreamFallbackError(Exception):
        pass

    seen_temps: list[float] = []
    stream_calls = 0

    class FlakyStreamGateway:
        def complete(
            self,
            role: RoleName,
            model_config: RoleModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            raise AssertionError("Should recover on streaming retry before final non-stream fallback")

        def complete_stream(
            self,
            role: RoleName,
            model_config: RoleModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            on_token_rate: Any = None,
        ) -> LLMResponse:
            nonlocal stream_calls
            stream_calls += 1
            seen_temps.append(model_config.temperature)
            if stream_calls == 1:
                raise MidStreamFallbackError(
                    "APIConnectionError: OpenAIException - XML syntax error on line 26: "
                    "element <function> closed by </parameter>"
                )
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Recovered after mid-stream XML glitch",
                    "acceptance_criteria": ["AC 1"],
                    "out_of_scope": [],
                    "blocked_reason": "",
                    "missing_prerequisites": [],
                }
            )

    events: list[dict[str, Any]] = []
    budget = CostBudgetTracker(GuardrailsConfig())
    output, _transcript, _usage = run_structured_role_loop(
        gateway=FlakyStreamGateway(),
        role=RoleName.PRODUCT_OWNER,
        model_config=RoleModelConfig(max_tool_steps=2, temperature=0.0),
        system_prompt="Return JSON.",
        user_prompt="Validate.",
        budget=budget,
        schema_cls=ProductOwnerOutput,
        on_event=events.append,
    )
    assert output.summary == "Recovered after mid-stream XML glitch"
    assert stream_calls == 2
    assert seen_temps == [0.0, 0.2]
    retry_events = [e for e in events if e.get("type") == "llm_retry"]
    assert len(retry_events) == 1
    assert retry_events[0]["tool_parse_glitch"] is True


def test_persistent_api_error_exhausts_retries_and_falls_back_non_stream_while_auth_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import vibefab.llm as llm_mod

    monkeypatch.setattr(llm_mod, "_TRANSIENT_RETRY_DELAYS", (0.0, 0.0, 0.0))

    class APIConnectionError(Exception):
        pass

    class AuthenticationError(Exception):
        status_code = 401

    # 1. Persistent streaming connection error tries stream 3x then falls back to non-stream on 4th
    stream_attempts = 0
    non_stream_attempts = 0

    class AlwaysDownGateway:
        def complete(
            self,
            role: RoleName,
            model_config: RoleModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            nonlocal non_stream_attempts
            non_stream_attempts += 1
            raise APIConnectionError("connection reset by peer")

        def complete_stream(
            self,
            role: RoleName,
            model_config: RoleModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            on_token_rate: Any = None,
        ) -> LLMResponse:
            nonlocal stream_attempts
            stream_attempts += 1
            raise APIConnectionError("connection reset by peer")

    budget = CostBudgetTracker(GuardrailsConfig())
    with pytest.raises(APIConnectionError):
        run_structured_role_loop(
            gateway=AlwaysDownGateway(),
            role=RoleName.PRODUCT_OWNER,
            model_config=RoleModelConfig(max_tool_steps=2),
            system_prompt="Return JSON.",
            user_prompt="Validate.",
            budget=budget,
            schema_cls=ProductOwnerOutput,
            on_event=lambda _ev: None,
        )
    assert stream_attempts == 3
    assert non_stream_attempts == 1

    # 2. Non-retryable auth error fails immediately on attempt 1 (zero retries)
    auth_attempts = 0

    class BadAuthGateway:
        def complete(
            self,
            role: RoleName,
            model_config: RoleModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            nonlocal auth_attempts
            auth_attempts += 1
            raise AuthenticationError("invalid api key")

    with pytest.raises(AuthenticationError):
        run_structured_role_loop(
            gateway=BadAuthGateway(),
            role=RoleName.PRODUCT_OWNER,
            model_config=RoleModelConfig(max_tool_steps=2),
            system_prompt="Return JSON.",
            user_prompt="Validate.",
            budget=CostBudgetTracker(GuardrailsConfig()),
            schema_cls=ProductOwnerOutput,
        )
    assert auth_attempts == 1


def test_run_bounded_tool_loop_recovers_from_narration_and_length_truncation(
    tmp_path: Path,
) -> None:
    from vibefab.llm import StructuredOutputParseError, parse_structured_output

    with pytest.raises(StructuredOutputParseError):
        parse_structured_output("<think>only thinking</think>", ProductOwnerOutput)

    (tmp_path / "hello.txt").write_text("hi\n", encoding="utf-8")
    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=39, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    toolbox = WorkspaceToolbox(runner, handle, allowed_tools=READ_ONLY_TOOLS)
    events: list[dict[str, Any]] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if idx == 0:
            # Simulates a model hitting max_tokens right after narrating its next edit.
            return LLMResponse(
                content="Now I have enough context. Writing `pre_decrypt.rs`:",
                tool_calls=[],
                finish_reason="length",
            )
        if idx == 1:
            # Simulates plain prose narration without a tool call or JSON object.
            return LLMResponse(
                content="Let me inspect hello.txt next.",
                tool_calls=[],
                finish_reason="stop",
            )
        if idx == 2:
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="c1",
                        name="read_file",
                        arguments={"path": "hello.txt"},
                    )
                ]
            )
        return json_response(
            {
                "decision": "proceed",
                "summary": "Recovered after truncated narration",
                "acceptance_criteria": ["AC 1"],
                "out_of_scope": [],
                "blocked_reason": "",
                "missing_prerequisites": [],
            }
        )

    gateway = ScriptedGateway(handler)
    budget = CostBudgetTracker(GuardrailsConfig())
    output, transcript, _usage = run_structured_role_loop(
        gateway=gateway,
        role=RoleName.PRODUCT_OWNER,
        model_config=RoleModelConfig(max_tool_steps=8),
        system_prompt="Return JSON.",
        user_prompt="Validate.",
        budget=budget,
        schema_cls=ProductOwnerOutput,
        toolbox=toolbox,
        on_event=events.append,
    )
    assert output.decision == "proceed"
    assert output.summary == "Recovered after truncated narration"
    assert len(gateway.calls) == 4
    retry_events = [e for e in events if e.get("type") == "empty_turn_retry"]
    assert len(retry_events) == 2
    assert retry_events[0].get("reason") == "truncated_length"
    assert retry_events[1].get("reason") == "narration_no_json"
    assert any("compact skeleton first" in str(m.get("content", "")) for m in transcript)
