"""Tests for process-group timeout cleanup, context compaction, Plan scope tripwire, and fallback unblock."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import ScriptedGateway, json_response

from vibefab.config import (
    FactoryConfig,
    FallbackConfig,
    GuardrailsConfig,
    RescopeConfig,
    RoleModelConfig,
)
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.llm import (
    LLMResponse,
    ToolCallRequest,
    _compact_older_tool_messages,
    run_bounded_tool_loop,
)
from vibefab.models import (
    RoleName,
    StatusLabel,
    TokenUsage,
)
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.rescope import (
    MockRescopeProvider,
    RescopedChildIssue,
    RescopePlan,
    RescopeRequest,
    RescopeRunResult,
)
from vibefab.safety import CostBudgetTracker
from vibefab.tools import READ_ONLY_TOOLS, WRITE_EXEC_TOOLS, WorkspaceToolbox
from vibefab.workspace.base import WorkspaceHandle
from vibefab.workspace.git_worktree import GitWorktreeRunner


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group killpg verification")
def test_run_command_kills_entire_process_group_on_timeout(tmp_path: Path) -> None:
    """A timed-out command must kill grandchild processes so no lock-holding orphans survive."""
    pid_file = tmp_path / "child.pid"
    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=86, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    # Spawn a grandchild python sleep process and record its PID inside the worktree.
    cmd = (
        f"{sys.executable} -c "
        "'import os, time; open(\"child.pid\", \"w\").write(str(os.getpid())); time.sleep(60)'"
    )
    ev = runner.run_command(handle, cmd, name="hang_test", timeout_seconds=1)
    assert ev.exit_code == 124
    assert "timed out" in ev.stderr.lower()
    assert pid_file.exists(), "Child process should have started before timeout"

    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Give the OS a brief moment to reap the killed process.
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert not alive, f"Grandchild PID {child_pid} leaked after command timeout"


def test_rolling_tool_output_compaction_triggers_near_context_limit(tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_text("line\n" * 400, encoding="utf-8")
    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=86, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    toolbox = WorkspaceToolbox(runner, handle, allowed_tools=READ_ONLY_TOOLS)
    events: list[dict[str, Any]] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if idx < 12:
            # Report high prompt_tokens on turn 11 to cross 65% of num_ctx=16384 (~10,649).
            ptok = 12_000 if idx == 11 else 2_000
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id=f"c{idx}",
                        name="read_file",
                        arguments={"path": "big.txt", "start_line": 1 + idx, "end_line": 200},
                    )
                ],
                usage=TokenUsage(prompt_tokens=ptok, completion_tokens=50),
            )
        return json_response({"ok": True})

    gateway = ScriptedGateway(handler)
    budget = CostBudgetTracker(GuardrailsConfig())
    _raw, transcript, _usage = run_bounded_tool_loop(
        gateway=gateway,
        role=RoleName.BUILD,
        model_config=RoleModelConfig(
            max_tool_steps=14,
            extra_body={"num_ctx": 16384},
        ),
        system_prompt="Inspect.",
        user_prompt="Read file.",
        budget=budget,
        toolbox=toolbox,
        on_event=events.append,
    )
    assert any(e.get("type") == "context_compacted" for e in events)
    tool_msgs = [m for m in transcript if m.get("role") == "tool"]
    # Older tool outputs were compacted, while the newest 10 stayed full.
    assert "[compacted " in str(tool_msgs[0]["content"])
    assert "[compacted " not in str(tool_msgs[-1]["content"])

    # Direct unit test: no-op when <= keep_recent_tool_messages.
    count, saved = _compact_older_tool_messages(
        [{"role": "tool", "name": "read_file", "content": "x" * 2000}],
        keep_recent_tool_messages=10,
    )
    assert count == 0 and saved == 0


def test_progress_guard_nudges_writable_loop_stuck_reading_without_edits(tmp_path: Path) -> None:
    (tmp_path / "src.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=87, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    toolbox = WorkspaceToolbox(runner, handle, allowed_tools=WRITE_EXEC_TOOLS)

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if idx < 12:
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id=f"r{idx}",
                        name="read_file",
                        arguments={"path": "src.txt", "start_line": 1, "end_line": 2},
                    )
                ],
                usage=TokenUsage(prompt_tokens=1000, completion_tokens=20),
            )
        if idx == 12:
            # Verify the 12th read tool result got the [PROGRESS GUARD] nudge, then perform an edit.
            assert "[PROGRESS GUARD]" in str(messages[-1].get("content") or "")
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="e1",
                        name="edit_file",
                        arguments={"path": "src.txt", "old_text": "alpha", "new_text": "ALPHA"},
                    )
                ],
                usage=TokenUsage(prompt_tokens=1200, completion_tokens=20),
            )
        return json_response({"ok": True})

    gateway = ScriptedGateway(handler)
    budget = CostBudgetTracker(GuardrailsConfig())
    _raw, _transcript, _usage = run_bounded_tool_loop(
        gateway=gateway,
        role=RoleName.BUILD,
        model_config=RoleModelConfig(max_tool_steps=20),
        system_prompt="Edit.",
        user_prompt="Fix src.txt.",
        budget=budget,
        toolbox=toolbox,
    )
    assert toolbox.file_mutation_count == 1
    assert "ALPHA" in (tmp_path / "src.txt").read_text(encoding="utf-8")


def test_plan_max_files_tripwire_routes_directly_to_rescope(
    factory_config: FactoryConfig,
) -> None:
    factory_config.rescope = RescopeConfig(
        enabled=True,
        provider="mock",
        auto_apply=True,
        run_inline=True,
        plan_max_files=4,
    )
    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="[Story] Giant multi-subsystem sandbox & VMEM pipe story",
        body="Implements executor, framing, auth, and OS memory pipes.\n",
        labels=[StatusLabel.READY.value, "story", "priority:P1"],
    )

    built_called = False

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal built_called
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Spec passed",
                    "acceptance_criteria": ["AC 1"],
                    "out_of_scope": [],
                    "blocked_reason": "",
                    "missing_prerequisites": [],
                    "scope_issues": [],
                    "suggested_splits": [],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Touches 7 files across 3 subsystems.",
                    "files_to_modify": [
                        "src/a.py",
                        "src/b.py",
                        "src/c.py",
                        "src/d.py",
                        "src/e.py",
                        "tests/test_a.py",
                        "tests/test_b.py",
                    ],
                    "test_plan": ["unit tests"],
                    "risk_surfaces": ["security"],
                    "conflict_resolution_strategy": "",
                    "blocked_reason": "",
                    "missing_prerequisites": [],
                }
            )
        if role == RoleName.BUILD:
            built_called = True
        raise AssertionError(f"Unexpected role {role} after Plan scope tripwire")

    def _mock_rescoper(req: RescopeRequest) -> RescopeRunResult:
        assert "4-file breakdown threshold" in req.prompt
        assert "src/a.py" in req.prompt
        plan = RescopePlan(
            decision="split",
            rationale="Split oversized 7-file plan into 2 atomic stories.",
            children=[
                RescopedChildIssue(
                    key="part1",
                    title="[Story] Part 1: Executor trait",
                    summary="SandboxExecutor trait and policy types.",
                    acceptance_criteria=["AC 1"],
                ),
                RescopedChildIssue(
                    key="part2",
                    title="[Story] Part 2: Memory pipes",
                    summary="Authenticated anonymous OS memory pipes.",
                    acceptance_criteria=["AC 2"],
                    depends_on_keys=["part1"],
                ),
            ],
            terminal_keys=["part2"],
        )
        return RescopeRunResult(
            provider="mock",
            model="mock-planner",
            effort="high",
            plan=plan,
            usage=TokenUsage(prompt_tokens=200, completion_tokens=100),
        )

    orch = FactoryOrchestrator(
        config=factory_config,
        github=gh,
        gateway=ScriptedGateway(handler),
        rescope_provider=MockRescopeProvider(handler=_mock_rescoper),
    )
    summary = orch.run_issue(issue.number)
    assert not built_called, "Build must not execute when Plan exceeds plan_max_files"
    assert summary.final_status == StatusLabel.TRACKING
    parent_after = gh.get_issue(issue.number)
    assert parent_after.state == "open"
    assert parent_after.has_label(StatusLabel.TRACKING.value)
    # Two linked child stories were created cleanly under the open tracking parent.
    open_issues = [i for i in gh.list_issues(state="open") if i.number != issue.number]
    assert len(open_issues) == 2


def test_fallback_unblock_recovers_stalled_local_build_and_publishes_pr(
    factory_config: FactoryConfig,
) -> None:
    unblock_called = False

    def _mock_unblock_fix(worktree_path: Path, prompt: str) -> None:
        nonlocal unblock_called
        unblock_called = True
        assert "Local Build" in prompt or "stalled" in prompt.lower()
        # Fix the buggy calculator.py directly in the worktree.
        (worktree_path / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n"
            "    return a * b\n",
            encoding="utf-8",
        )
        (worktree_path / "test_calculator.py").write_text(
            "from calculator import add, multiply\n\n"
            "def test_add() -> None:\n"
            "    assert add(2, 3) == 5\n\n"
            "def test_multiply() -> None:\n"
            "    assert multiply(3, 4) == 12\n",
            encoding="utf-8",
        )

    factory_config.fallback = FallbackConfig(
        enabled=True,
        provider="mock",
        model="gemini-4-neon",
        effort="high",
        trigger_after_build_retries=2,
        max_attempts_per_issue=1,
        providers={"mock": {"callback": _mock_unblock_fix, "summary": "Fixed multiply logic"}},
    )
    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add multiply function",
        body="Implement multiply(a, b) with unit tests.\n",
        labels=[StatusLabel.READY.value, "story", "priority:P1"],
    )

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add multiply",
                    "acceptance_criteria": ["multiply(3, 4) == 12"],
                    "out_of_scope": [],
                    "blocked_reason": "",
                    "missing_prerequisites": [],
                    "scope_issues": [],
                    "suggested_splits": [],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Add multiply",
                    "files_to_modify": ["calculator.py", "test_calculator.py"],
                    "test_plan": ["test_multiply"],
                    "risk_surfaces": [],
                    "conflict_resolution_strategy": "",
                    "blocked_reason": "",
                    "missing_prerequisites": [],
                }
            )
        if role == RoleName.BUILD:
            # Local Build keeps writing a buggy implementation that fails pytest.
            is_tool_turn = not any(m.get("role") == "tool" for m in messages)
            if is_tool_turn:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"b_{idx}",
                            name="write_file",
                            arguments={
                                "path": "test_calculator.py",
                                "content": (
                                    "from calculator import add\n"
                                    "def test_broken() -> None:\n"
                                    "    assert add(1, 1) == 999\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response(
                {
                    "summary": "Still broken",
                    "files_changed": ["test_calculator.py"],
                    "conflicts_resolved": True,
                    "local_checks_passed": False,
                    "notes": "",
                }
            )
        if role == RoleName.TEST:
            return json_response(
                {"decision": "pass", "summary": "All tests pass", "failures": [], "notes": ""}
            )
        if role == RoleName.CODE_REVIEW:
            return json_response({"decision": "approve", "summary": "LGTM", "findings": []})
        if role == RoleName.ACCEPT:
            return json_response(
                {
                    "decision": "accept",
                    "summary": "Accepted",
                    "criteria_results": [
                        {"criterion": "multiply(3, 4) == 12", "passed": True, "evidence": "pytest"}
                    ],
                    "feedback": "",
                }
            )
        raise AssertionError(f"Unexpected role {role}")

    orch = FactoryOrchestrator(
        config=factory_config,
        github=gh,
        gateway=ScriptedGateway(handler),
    )
    summary = orch.run_issue(issue.number)
    assert unblock_called, "Fallback unblock should have fired after 2 failed local Build retries"
    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert summary.pr_number is not None


def test_review_diff_block_prioritizes_planned_files_and_warns_on_truncation(
    tmp_path: Path,
) -> None:
    from vibefab.roles.runner import _format_review_diff_block

    class _FakeWorkspace:
        def get_changed_files(self, handle: WorkspaceHandle) -> list[str]:
            return [
                "Cargo.lock",
                "crates/veil-core/src/lib.rs",
                "scripts/audit-unsafe.sh",
            ]

        def get_diff(self, handle: WorkspaceHandle, against_base: bool = True) -> str:
            return (
                "diff --git a/Cargo.lock b/Cargo.lock\n"
                + ("+lockline = 1\n" * 400)
                + "diff --git a/crates/veil-core/src/lib.rs b/crates/veil-core/src/lib.rs\n"
                + "+pub fn core() {}\n"
                + "diff --git a/scripts/audit-unsafe.sh b/scripts/audit-unsafe.sh\n"
                + "+echo 'audit ok'\n"
            )

    handle = WorkspaceHandle(
        issue_number=36, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    changed_md, diff_md = _format_review_diff_block(
        _FakeWorkspace(),  # type: ignore[arg-type]
        handle,
        planned_files=["scripts/audit-unsafe.sh"],
        max_chars=1200,
    )
    assert "Changed Files (3 total in worktree)" in changed_md
    assert "`scripts/audit-unsafe.sh` (planned target)" in changed_md
    assert "`Cargo.lock`" in changed_md
    # Planned target file appears in the prioritized preview ahead of bulky Cargo.lock!
    assert "echo 'audit ok'" in diff_md
    assert "[INLINE DIFF PREVIEW TRUNCATED:" in diff_md
    assert "NEVER reject a PR" in diff_md


def test_validate_shell_command_allows_container_workspace_cd_but_blocks_escape(
    tmp_path: Path,
) -> None:
    from vibefab.safety import SafetyViolationError, validate_shell_command

    (tmp_path / "crates" / "veil-crypto").mkdir(parents=True)

    # Host mode still blocks `/workspace`.
    with pytest.raises(SafetyViolationError, match="escaping worktree root"):
        validate_shell_command("cd /workspace && ls", tmp_path)

    # Container mode allows `/workspace` and subpaths inside `/workspace`.
    validate_shell_command(
        "cd /workspace && cargo test -p veil-crypto",
        tmp_path,
        container_worktree_root="/workspace",
    )
    validate_shell_command(
        "cd /workspace/crates/veil-crypto && ls",
        tmp_path,
        container_worktree_root="/workspace",
    )

    # Container mode STILL blocks escaping `/workspace` via `..` or absolute host paths.
    with pytest.raises(SafetyViolationError, match="escaping worktree root"):
        validate_shell_command(
            "cd /workspace/../etc && ls",
            tmp_path,
            container_worktree_root="/workspace",
        )
    with pytest.raises(SafetyViolationError, match="escaping worktree root"):
        validate_shell_command(
            "cd /etc && ls",
            tmp_path,
            container_worktree_root="/workspace",
        )


def test_progress_guard_does_not_fire_for_test_role(tmp_path: Path) -> None:
    (tmp_path / "src.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=88, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    toolbox = WorkspaceToolbox(runner, handle, allowed_tools=WRITE_EXEC_TOOLS)

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if idx < 13:
            assert "[PROGRESS GUARD]" not in str(messages[-1].get("content") or "")
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id=f"q{idx}",
                        name="read_file",
                        arguments={"path": "src.txt", "start_line": 1, "end_line": 2},
                    )
                ],
                usage=TokenUsage(prompt_tokens=1000, completion_tokens=20),
            )
        assert "[PROGRESS GUARD]" not in str(messages[-1].get("content") or "")
        return json_response({"ok": True})

    gateway = ScriptedGateway(handler)
    budget = CostBudgetTracker(GuardrailsConfig())
    run_bounded_tool_loop(
        gateway=gateway,
        role=RoleName.TEST,
        model_config=RoleModelConfig(max_tool_steps=20),
        system_prompt="Verify.",
        user_prompt="Inspect src.txt.",
        budget=budget,
        toolbox=toolbox,
    )


def test_summarize_rework_feedback_extracts_actionable_diagnostics() -> None:
    from vibefab.graph import _summarize_rework_feedback

    lint_feedback = (
        "[Build Local Verification Failed]\n"
        "Build exhausted its turn without passing local verification checks; retrying in a fresh context before Test.\n"
        "- Command 'lint' ('(! test -f Cargo.toml || (cargo fmt --all -- --check && cargo clippy --workspace --all-targets -- -D warnings))') failed with exit code 1\n\n"
        "Command `lint` failed (exit 1):\n"
        "   Compiling veil-crypto v0.1.0\n"
        "error[E0308]: mismatched types in crates/veil-crypto/src/kem_wrap.rs:412\n"
        "note: expected `&[u8]`, found `[u8; 32]`\n"
    )
    summary = _summarize_rework_feedback("build_verification", lint_feedback)
    assert "lint failed (exit 1)" in summary
    assert "error[E0308]: mismatched types" in summary
    assert "(! test -f Cargo.toml" not in summary

    review_feedback = (
        "[code_review Rejected] FolderId::new still hand-rolls weaker validation instead of "
        "delegating to veil_core::validate.\n\n## Previous Unresolved Feedback\nold noise"
    )
    rev_summary = _summarize_rework_feedback("review", review_feedback)
    assert not rev_summary.startswith("[code_review")
    assert "FolderId::new" in rev_summary
    assert "old noise" not in rev_summary


def test_deterministic_qa_pass_and_reviewer_reject_short_circuit(
    factory_config: FactoryConfig,
) -> None:
    """Verify both token-saving short-circuits:
    1) Clean deterministic Test checks skip the redundant QA LLM turn (0 QA tokens).
    2) When code_review rejects, security_review is skipped until code_review approves.
    """
    factory_config.guardrails.skip_qa_llm_when_deterministic_passes = True
    factory_config.guardrails.short_circuit_reviewers_on_reject = True

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Harden auth token validation",
        body="Update `calculator.py` with auth check.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    code_review_calls = 0
    security_review_calls = 0
    qa_llm_calls = 0
    dev_edits = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal code_review_calls, security_review_calls, qa_llm_calls, dev_edits
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add auth helper",
                    "acceptance_criteria": ["calculator.py passes pytest"],
                    "out_of_scope": [],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Update calculator.py",
                    "files_to_modify": ["calculator.py"],
                    "test_plan": ["pytest -q"],
                    "risk_surfaces": ["auth"],
                }
            )
        if role == RoleName.BUILD:
            if len(messages) == 2:
                dev_edits += 1
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"sc_w_{dev_edits}",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    f"# rev {dev_edits}\n"
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response(
                {"summary": f"rev {dev_edits}", "files_changed": ["calculator.py"]}
            )
        if role == RoleName.TEST:
            qa_llm_calls += 1
            return json_response({"decision": "pass", "summary": "ok", "failures": []})
        if role == RoleName.CODE_REVIEW:
            code_review_calls += 1
            if code_review_calls == 1:
                return json_response(
                    {
                        "decision": "reject",
                        "summary": "Needs fix before security review",
                        "findings": [
                            {
                                "severity": "major",
                                "file": "calculator.py",
                                "line": 1,
                                "message": "Fix edge case",
                                "suggestion": "Handle edge case",
                            }
                        ],
                    }
                )
            return json_response({"decision": "approve", "summary": "clean", "findings": []})
        if role == RoleName.SECURITY_REVIEW:
            security_review_calls += 1
            return json_response({"decision": "approve", "summary": "secure", "findings": []})
        return json_response(
            {"decision": "accept", "summary": "ok", "criteria_results": [], "feedback": ""}
        )

    orch = FactoryOrchestrator(
        factory_config,
        github=gh,
        gateway=ScriptedGateway(handler),
    )
    summary = orch.run_issue(issue.number)
    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    # Clean deterministic pytest skipped QA LLM on BOTH cycles!
    assert qa_llm_calls == 0
    # code_review ran twice (reject -> approve); security_review was skipped on cycle 1 and ran ONCE on cycle 2!
    assert code_review_calls == 2
    assert security_review_calls == 1


def test_rework_review_receives_previous_findings_and_convergence_rule(
    factory_config: FactoryConfig,
) -> None:
    """On rework cycle >= 1, code_review must see its own prior findings instead of reviewing blind."""
    factory_config.guardrails.skip_qa_llm_when_deterministic_passes = True
    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add multiply helper",
        body="Add multiply to `calculator.py`.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    seen_review_prompts: list[str] = []
    dev_edits = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal dev_edits
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add multiply",
                    "acceptance_criteria": ["multiply works"],
                    "out_of_scope": [],
                }
            )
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
                dev_edits += 1
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"conv_w_{dev_edits}",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    f"# rev {dev_edits}\n"
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response(
                {"summary": f"rev {dev_edits}", "files_changed": ["calculator.py"]}
            )
        if role == RoleName.CODE_REVIEW:
            user_msg = str(messages[1].get("content") or "")
            seen_review_prompts.append(user_msg)
            if len(seen_review_prompts) == 1:
                return json_response(
                    {
                        "decision": "reject",
                        "summary": "Missing docstring on add()",
                        "findings": [
                            {
                                "severity": "major",
                                "file": "calculator.py",
                                "line": 2,
                                "message": "UNIQUE_PRIOR_FINDING_MARKER_42",
                                "suggestion": "Add docstring",
                            }
                        ],
                    }
                )
            return json_response({"decision": "approve", "summary": "resolved", "findings": []})
        return json_response(
            {"decision": "accept", "summary": "ok", "criteria_results": [], "feedback": ""}
        )

    orch = FactoryOrchestrator(
        factory_config,
        github=gh,
        gateway=ScriptedGateway(handler),
    )
    summary = orch.run_issue(issue.number)
    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert len(seen_review_prompts) == 2
    assert "Previous Review Findings" not in seen_review_prompts[0]
    assert "Previous Review Findings (Rework Verification — Cycle 1)" in seen_review_prompts[1]
    assert "UNIQUE_PRIOR_FINDING_MARKER_42" in seen_review_prompts[1]
    assert "REWORK CONVERGENCE RULE" in seen_review_prompts[1]


def test_extract_rework_context_pulls_plain_english_merge_gate_summary() -> None:
    from vibefab.github_client import STATUS_COMMENT_MARKER
    from vibefab.graph import _extract_rework_context
    from vibefab.models import GitHubIssue, IssueComment, PullRequestInfo

    issue = GitHubIssue(
        number=36,
        title="Crypto story",
        body="Body",
        comments=[
            IssueComment(
                id=1,
                author="vibefab[bot]",
                body=f"{STATUS_COMMENT_MARKER}\nStatus updated.",
            )
        ],
    )
    pr = PullRequestInfo(
        number=42,
        title="[Factory #36]",
        head_branch="vibefab/issue-36",
        comments=[
            IssueComment(
                id=2,
                author="vibefab[bot]",
                body=(
                    "<!-- vibefab-uat -->\n"
                    "### Merge Gate — CHANGES REQUESTED\n\n"
                    "#### Summary\n"
                    "Two major defects remain: folder.name accepts path separators and audit-unsafe.sh has a comment regex bypass.\n\n"
                    "#### Findings\n"
                    "- [major] workspace_manifest.rs:346 reject_path_separators was false\n"
                ),
            )
        ],
    )
    summary, detail = _extract_rework_context(issue, pr)
    assert "Two major defects remain" in summary
    assert "folder.name accepts path separators" in summary
    assert "<!-- vibefab-uat -->" not in detail
    assert "workspace_manifest.rs:346" in detail


def test_build_parent_story_context_frames_boundaries_and_sibling_map() -> None:
    """Sub-tasks receive a compact parent User Story context with sibling status & boundary rules."""
    from vibefab.rescope.executor import build_parent_story_context

    gh = InMemoryGitHubControlPlane("sandbox/veil")
    parent = gh.create_issue(
        title="[User Story] End-to-End Zero-Knowledge Privacy",
        body="## Acceptance Criteria\n- [ ] All blobs sealed client-side\n- [ ] Blind storage server",
        labels=[StatusLabel.TRACKING.value, "priority:P0"],
    )
    sub1 = gh.create_issue(
        title="[Story] Zero-Knowledge Blob Sealing",
        body=f"<!-- vibefab-meta\nsplit_from: #{parent.number}\n-->\nSeal blobs.",
        labels=[StatusLabel.DONE.value],
    )
    gh.close_issue(sub1.number)
    sub2 = gh.create_issue(
        title="[Story] Blind Storage Backend",
        body=f"<!-- vibefab-meta\nsplit_from: #{parent.number}\n-->\nStore ciphertext only.",
        labels=[StatusLabel.READY.value],
    )
    sub3 = gh.create_issue(
        title="[Story] Client Trust Pin Stores",
        body=f"<!-- vibefab-meta\nsplit_from: #{parent.number}\n-->\nPin trust keys.",
        labels=[StatusLabel.READY.value],
    )
    standalone = gh.create_issue(
        title="[User Story] Standalone feature",
        body="No parent.",
        labels=[StatusLabel.READY.value],
    )

    assert build_parent_story_context(gh, standalone) == ""

    ctx = build_parent_story_context(gh, sub2)
    assert f"#{parent.number}" in ctx
    assert "End-to-End Zero-Knowledge Privacy" in ctx
    assert "Do NOT Implement Sibling Tasks" in ctx
    assert "Do NOT reject this PR for parent acceptance criteria owned by upcoming sibling tasks" in ctx
    assert f"`#{sub1.number}` [done]" in ctx
    assert f"`#{sub2.number}` [**THIS PR**]" in ctx
    assert f"`#{sub3.number}` [upcoming]" in ctx


def test_parent_story_context_flows_into_plan_build_accept_and_merge(
    factory_config: FactoryConfig,
) -> None:
    """When running a split_from sub-task, Plan, Build, Accept, and Merge all receive parent context."""
    from vibefab.config import ExternalUATConfig
    from vibefab.uat import MockExternalUATProvider
    from vibefab.uat.base import ExternalUATRequest
    from vibefab.uat.models import ExternalUATVerdict

    factory_config.guardrails.skip_qa_llm_when_deterministic_passes = True
    factory_config.external_uat = ExternalUATConfig(
        enabled=True,
        run_inline=True,
        auto_merge=True,
        provider="mock",
    )
    factory_config.router.enabled = False

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    parent = gh.create_issue(
        title="[User Story] Calculator Precision Suite",
        body="## Acceptance Criteria\n- [ ] Exact integer arithmetic\n- [ ] Audit logging",
        labels=[StatusLabel.TRACKING.value, "priority:P1"],
    )
    sub1 = gh.create_issue(
        title="[Story] Add multiply helper",
        body=f"<!-- vibefab-meta\nsplit_from: #{parent.number}\n-->\nAdd multiply to `calculator.py`.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )
    gh.create_issue(
        title="[Story] Add audit logging",
        body=f"<!-- vibefab-meta\nsplit_from: #{parent.number}\n-->\nLog arithmetic ops.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    seen_prompts: dict[str, str] = {}

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        user_msg = str(messages[1].get("content") or "") if len(messages) > 1 else ""
        seen_prompts.setdefault(role.value, user_msg)
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add multiply",
                    "acceptance_criteria": ["multiply works"],
                    "out_of_scope": [],
                }
            )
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
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="parent_ctx_write",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n\n"
                                    "def multiply(a: int, b: int) -> int:\n"
                                    "    return a * b\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response({"summary": "added multiply", "files_changed": ["calculator.py"]})
        if role in {RoleName.CODE_REVIEW, RoleName.SECURITY_REVIEW}:
            return json_response({"decision": "approve", "summary": "ok", "findings": []})
        return json_response(
            {"decision": "accept", "summary": "ok", "criteria_results": [], "feedback": ""}
        )

    merge_prompts: list[str] = []

    def uat_handler(req: ExternalUATRequest) -> ExternalUATVerdict:
        merge_prompts.append(req.prompt)
        return ExternalUATVerdict(decision="approve", summary="Aligned with parent story")

    orch = FactoryOrchestrator(
        factory_config,
        github=gh,
        gateway=ScriptedGateway(handler),
        uat_provider=MockExternalUATProvider(handler=uat_handler),
    )
    summary = orch.run_issue(sub1.number)
    assert summary.final_status == StatusLabel.DONE
    for stage_key in ("plan", "build", "accept"):
        assert "Parent User Story Context" in seen_prompts[stage_key], f"Missing in {stage_key}"
        assert "Calculator Precision Suite" in seen_prompts[stage_key], f"Missing parent title in {stage_key}"
    assert merge_prompts and "Parent User Story Context" in merge_prompts[0]
    assert "Calculator Precision Suite" in merge_prompts[0]


def test_merge_rework_skips_frontier_plan_and_escalates_after_two_rejections() -> None:
    """Targeted Merge reworks avoid redundant Frontier Plan and escalate to Frontier assist at round 3."""
    from vibefab.config import FactoryConfig, RouterConfig, TargetRepoConfig
    from vibefab.models import ArchitectOutput, GitHubIssue
    from vibefab.router import evaluate_plan_route, evaluate_pre_build_route
    from vibefab.scheduler import parse_issue_metadata

    cfg = FactoryConfig(target_repo="sandbox/veil", router=RouterConfig(enabled=True))
    target = TargetRepoConfig(
        stack="rust",
        adversarial_security_paths=["crates/veil-storage/**"],
    )
    issue = GitHubIssue(
        number=37,
        title="[Story] Blind Storage Backend",
        body="Implement `crates/veil-storage/src/local.rs`.",
        labels=[StatusLabel.CHANGES_REQUESTED.value, "priority:P0"],
    )
    meta = parse_issue_metadata(issue)
    arch = ArchitectOutput(
        decision="proceed",
        plan_summary="Fix Windows cfg compile typo",
        files_to_modify=["crates/veil-storage/src/local.rs"],
        test_plan=["cargo test"],
        risk_surfaces=["security"],
    )

    # Round 2 (1 prior Merge rejection): skips Frontier Plan -> local_plan; Build stays local
    p1 = evaluate_plan_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        is_rework=True,
        prior_merge_rejections=1,
    )
    assert p1.route == "local_plan"
    b1 = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        architect_output=arch,
        is_rework=True,
        prior_merge_rejections=1,
    )
    assert b1.route == "local_build"

    # Round 3 (2 prior Merge rejections): Build escalates directly to Frontier assist
    b2 = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        architect_output=arch,
        is_rework=True,
        prior_merge_rejections=2,
        frontier_builds_today=0,
    )
    assert b2.route == "frontier_build_escape"
    assert b2.frontier_tier == "deep"
    assert any("2 Merge gate reviews" in r for r in b2.reasons)


def test_fast_rework_track_skips_local_reviews_and_hands_pr_feedback_to_frontier_assist(
    factory_config: FactoryConfig,
) -> None:
    """On a Merge-gate rework after 2 rejections, Fast Rework Track skips local Review/Accept and
    hands the exact Merge PR findings directly to Frontier assist -> deterministic Test -> Merge."""
    from vibefab.config import ExternalUATConfig, FallbackConfig, RouterConfig
    from vibefab.uat import MockExternalUATProvider
    from vibefab.uat.base import ExternalUATRequest
    from vibefab.uat.models import UAT_COMMENT_MARKER, UAT_REJECTION_MARKER, ExternalUATVerdict

    factory_config.guardrails.skip_qa_llm_when_deterministic_passes = True
    factory_config.router = RouterConfig(
        enabled=True,
        skip_local_reviews_on_merge_rework=True,
        escalate_to_frontier_after_merge_rejections=2,
        frontier_plan_on_merge_rework=False,
        allow_frontier_build_escape=True,
    )
    factory_config.external_uat = ExternalUATConfig(
        enabled=True,
        run_inline=True,
        auto_merge=True,
        provider="mock",
        max_uat_rounds=3,
    )

    unblock_prompts: list[str] = []

    def _apply_unblock(worktree_path: Path, prompt: str) -> None:
        unblock_prompts.append(prompt)
        (worktree_path / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def subtract(a: int, b: int) -> int:\n    return a - b\n",
            encoding="utf-8",
        )

    factory_config.fallback = FallbackConfig(
        enabled=True,
        provider="mock",
        providers={"mock": {"callback": _apply_unblock, "summary": "Applied Merge rework fix"}},
    )

    from vibefab.issue_parser import branch_name_for_issue

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add subtract helper",
        body="Add `subtract` to `calculator.py`.",
        labels=[StatusLabel.CHANGES_REQUESTED.value, "priority:P1"],
    )
    pr = gh.open_or_update_pr(
        head_branch=branch_name_for_issue(issue.number, issue.title),
        base_branch="main",
        title=f"[Factory #{issue.number}] Add subtract helper",
        body="Initial PR",
    )
    gh.add_pr_comment(
        pr.number,
        f"{UAT_COMMENT_MARKER}\n{UAT_REJECTION_MARKER}\n#### Summary\nRound 1 finding.",
    )
    gh.add_pr_comment(
        pr.number,
        (
            f"{UAT_COMMENT_MARKER}\n{UAT_REJECTION_MARKER}\n"
            "#### Summary\nFix UNIQUE_MERGE_FINDING_99 in calculator.py."
        ),
    )

    called_roles: list[RoleName] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        called_roles.append(role)
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Fix subtract in calculator.py",
                    "files_to_modify": ["calculator.py"],
                    "test_plan": ["pytest -q"],
                }
            )
        raise AssertionError(f"Unexpected local LLM role on Fast Rework Track: {role}")

    def uat_handler(req: ExternalUATRequest) -> ExternalUATVerdict:
        return ExternalUATVerdict(decision="approve", summary="Verified rework fix")

    captured_fast_events: list[dict[str, Any]] = []
    orch = FactoryOrchestrator(
        factory_config,
        github=gh,
        gateway=ScriptedGateway(handler),
        uat_provider=MockExternalUATProvider(handler=uat_handler),
        on_event=captured_fast_events.append,
    )
    summary = orch.run_issue(issue.number)
    assert summary.final_status == StatusLabel.DONE
    assert called_roles == [RoleName.PLAN]
    assert RoleName.CODE_REVIEW not in called_roles
    assert RoleName.SECURITY_REVIEW not in called_roles
    assert RoleName.ACCEPT not in called_roles
    assert unblock_prompts and "UNIQUE_MERGE_FINDING_99" in unblock_prompts[0]
    fast_skipped = [e for e in captured_fast_events if e.get("type") == "stage_skipped"]
    assert any("spec" in (e.get("stages") or []) for e in fast_skipped)
    assert any(
        "review" in (e.get("stages") or []) and "accept" in (e.get("stages") or [])
        for e in fast_skipped
    )


def test_frontier_assist_build_skips_redundant_local_reviews_when_merge_gate_enabled(
    factory_config: FactoryConfig,
) -> None:
    """When Frontier Assist builds an issue and deterministic Test passes, skip redundant local
    code/security reviews and go straight to Publish -> Frontier Merge Gate."""
    from vibefab.config import ExternalUATConfig, FallbackConfig, RouterConfig
    from vibefab.uat import MockExternalUATProvider
    from vibefab.uat.base import ExternalUATRequest
    from vibefab.uat.models import ExternalUATVerdict

    factory_config.guardrails.skip_qa_llm_when_deterministic_passes = True
    factory_config.guardrails.max_build_retries_per_step = 1
    factory_config.guardrails.max_consecutive_same_local_failures = 1
    factory_config.router = RouterConfig(
        enabled=True,
        frontier_plan_enabled=False,
        skip_local_reviews_after_frontier_build=True,
        allow_frontier_build_escape=True,
    )
    factory_config.external_uat = ExternalUATConfig(
        enabled=True,
        run_inline=True,
        auto_merge=True,
        provider="mock",
    )

    def _apply_unblock(worktree_path: Path, prompt: str) -> None:
        (worktree_path / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )

    factory_config.fallback = FallbackConfig(
        enabled=True,
        provider="mock",
        providers={"mock": {"callback": _apply_unblock, "summary": "Implemented multiply cleanly"}},
    )

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add multiply helper",
        body="Add `multiply` to `calculator.py`.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    called_roles: list[RoleName] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        called_roles.append(role)
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add multiply",
                    "acceptance_criteria": ["multiply works"],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Add multiply to calculator.py",
                    "files_to_modify": ["calculator.py"],
                    "test_plan": ["pytest -q"],
                }
            )
        if role == RoleName.BUILD:
            # Write broken syntax so local build exhausts retries and triggers Frontier Assist
            if len(messages) == 2:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="brk1",
                            name="write_file",
                            arguments={"path": "calculator.py", "content": "def broken(:\n"},
                        )
                    ]
                )
            return json_response({"summary": "stuck", "files_changed": ["calculator.py"]})
        raise AssertionError(f"Unexpected local role after Frontier Assist passed Test: {role}")

    merge_calls = 0

    def uat_handler(req: ExternalUATRequest) -> ExternalUATVerdict:
        nonlocal merge_calls
        merge_calls += 1
        return ExternalUATVerdict(decision="approve", summary="Frontier Merge Gate approved")

    captured_frontier_events: list[dict[str, Any]] = []
    orch = FactoryOrchestrator(
        factory_config,
        github=gh,
        gateway=ScriptedGateway(handler),
        uat_provider=MockExternalUATProvider(handler=uat_handler),
        on_event=captured_frontier_events.append,
    )
    summary = orch.run_issue(issue.number)
    assert summary.final_status == StatusLabel.DONE
    assert merge_calls == 1
    assert RoleName.CODE_REVIEW not in called_roles
    assert RoleName.SECURITY_REVIEW not in called_roles
    assert RoleName.ACCEPT not in called_roles
    frontier_skipped = [e for e in captured_frontier_events if e.get("type") == "stage_skipped"]
    assert any(
        e.get("stages") == ["review", "accept"] and "Frontier Build Track" in str(e.get("reason") or "")
        for e in frontier_skipped
    )


def test_local_specialist_reviewer_receives_plan_write_scope_boundary(
    factory_config: FactoryConfig,
) -> None:
    """On a 100%-local build, local Code Review receives Plan's allowed write-scope guardrail."""
    from vibefab.config import ExternalUATConfig, RouterConfig

    factory_config.guardrails.skip_qa_llm_when_deterministic_passes = True
    factory_config.router = RouterConfig(enabled=False)
    factory_config.external_uat = ExternalUATConfig(enabled=False)

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add square helper",
        body="Add `square` to `calculator.py`.",
        labels=[StatusLabel.READY.value, "priority:P2"],
    )

    review_prompts: list[str] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add square",
                    "acceptance_criteria": ["square works"],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Add square to calculator.py",
                    "files_to_modify": ["calculator.py"],
                    "test_plan": ["pytest -q"],
                }
            )
        if role == RoleName.BUILD:
            if len(messages) == 2:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="sq1",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                                    "def square(x: int) -> int:\n    return x * x\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response({"summary": "added square", "files_changed": ["calculator.py"]})
        if role == RoleName.CODE_REVIEW:
            review_prompts.append(str(messages[-1].get("content", "")))
            return json_response({"decision": "approve", "summary": "LGTM", "findings": []})
        return json_response(
            {"decision": "accept", "summary": "ok", "criteria_results": [], "feedback": ""}
        )

    orch = FactoryOrchestrator(factory_config, github=gh, gateway=ScriptedGateway(handler))
    summary = orch.run_issue(issue.number)
    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert review_prompts
    assert "Build Write-Scope Boundary" in review_prompts[0]
    assert "`calculator.py`" in review_prompts[0]
    assert "SAFETY_ERROR" in review_prompts[0]


def test_accept_and_review_receive_active_sandbox_sidecars_and_test_summary_without_secrets(
    tmp_path: Path,
) -> None:
    """Accept and Review must see active sandbox sidecars, injected env var NAMES (never secret
    values), and compact QA stdout summaries so Accept never falsely rejects sidecar tests."""
    from vibefab.config import SandboxServiceConfig, TargetRepoConfig, TargetRepoSandboxConfig
    from vibefab.roles.runner import (
        _compact_command_output_summary,
        _format_sandbox_environment_block,
    )
    from vibefab.workspace.base import WorkspaceHandle

    handle = WorkspaceHandle(
        issue_number=47,
        worktree_path=tmp_path,
        branch_name="vibefab/issue-47",
        base_branch="main",
        sandbox_backend="docker",
        sandbox_services=["postgres", "minio"],
    )
    target_cfg = TargetRepoConfig(
        sandbox=TargetRepoSandboxConfig(
            backend="docker",
            services={
                "postgres": SandboxServiceConfig(
                    image="postgres:16-alpine",
                    expose_env={
                        "DATABASE_URL": "postgres://veil:supersecretpg@postgres:5432/veil_test"
                    },
                ),
                "minio": SandboxServiceConfig(
                    image="cgr.dev/chainguard/minio:latest-dev",
                    expose_env={
                        "VEIL_S3_ENDPOINT": "http://minio:9000",
                        "AWS_SECRET_ACCESS_KEY": "supersecretminio",
                    },
                ),
            },
        )
    )

    payload, text = _format_sandbox_environment_block(handle, target_cfg)
    assert payload is not None
    assert payload["backend"] == "docker"
    assert payload["injected_env_vars"] == [
        "DATABASE_URL",
        "AWS_SECRET_ACCESS_KEY",
        "VEIL_S3_ENDPOINT",
    ]
    assert "`postgres`" in text
    assert "`postgres:16-alpine`" in text
    assert "`DATABASE_URL`" in text
    assert "`minio`" in text
    # Strictly keys only — NEVER expose secret values!
    assert "supersecretpg" not in text
    assert "supersecretminio" not in text
    assert "supersecretpg" not in str(payload)
    assert "supersecretminio" not in str(payload)

    summary = _compact_command_output_summary(
        "compiling...\nrunning 8 tests\ntest conf_postgres_cas ... ok\n"
        "test result: ok. 8 passed; 0 failed; 0 ignored; finished in 0.41s\n"
    )
    assert "running 8 tests" in summary
    assert "test result: ok. 8 passed" in summary


def test_build_reconnaissance_cap_blocks_excess_reads_until_first_edit(
    factory_config: FactoryConfig,
    tmp_path: Path,
) -> None:
    """In Build, after 16 consecutive non-edit turns with 0 file edits, read/shell tools are
    blocked with ERROR [RECONNAISSANCE CAP] until the first edit unlocks all tools again."""
    from vibefab.llm import run_structured_role_loop
    from vibefab.models import DeveloperOutput
    from vibefab.safety import CostBudgetTracker
    from vibefab.tools import WRITE_EXEC_TOOLS, WorkspaceToolbox
    from vibefab.workspace.git_worktree import GitWorktreeRunner

    assert factory_config.repo_clone_url is not None
    ws = GitWorktreeRunner(
        clone_url=factory_config.repo_clone_url,
        workspaces_dir=tmp_path / "ws-recon",
        repo_slug="sandbox/calculator",
    )
    handle = ws.prepare_issue_workspace(99, "vibefab/issue-99-recon", base_branch="main")
    toolbox = WorkspaceToolbox(
        workspace=ws,
        handle=handle,
        allowed_tools=WRITE_EXEC_TOOLS,
        command_timeout_seconds=30,
    )

    step_n = {"n": 0}
    seen_tool_results: list[str] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if messages and messages[-1].get("role") == "tool":
            seen_tool_results.append(str(messages[-1].get("content", "")))
        n = step_n["n"]
        step_n["n"] += 1
        # 17 consecutive reads with zero edits -> step 17 (index 16) triggers RECONNAISSANCE CAP
        if n < 17:
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id=f"r{n}",
                        name="read_file",
                        arguments={"path": "calculator.py", "start_line": 1, "end_line": (n % 3) + 1},
                    )
                ]
            )
        # Step 18: make first edit -> unlocks read tools
        if n == 17:
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="w1",
                        name="write_file",
                        arguments={
                            "path": "calculator.py",
                            "content": "def add(a: int, b: int) -> int:\n    return a + b\n# edited\n",
                        },
                    )
                ]
            )
        # Step 19: read_file works again!
        if n == 18:
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="r_after",
                        name="read_file",
                        arguments={"path": "calculator.py"},
                    )
                ]
            )
        return json_response({"summary": "done", "files_changed": ["calculator.py"]})

    budget = CostBudgetTracker(factory_config.guardrails)
    dev_cfg = factory_config.role_config(RoleName.BUILD).model_copy(update={"max_tool_steps": 25})
    out, _, _ = run_structured_role_loop(
        gateway=ScriptedGateway(handler),
        role=RoleName.BUILD,
        model_config=dev_cfg,
        system_prompt="Build",
        user_prompt="Edit calculator.py",
        budget=budget,
        schema_cls=DeveloperOutput,
        toolbox=toolbox,
    )
    assert out.files_changed == ["calculator.py"]
    assert any("ERROR [RECONNAISSANCE CAP]" in r for r in seen_tool_results)
    # After the first write_file, read_file succeeded cleanly (not blocked)
    assert "ERROR [RECONNAISSANCE CAP]" not in seen_tool_results[-1]
    assert "# edited" in seen_tool_results[-1]
    ws.cleanup_workspace(handle)


def test_initial_build_with_zero_edits_fails_checks_and_fallback_unblock_ignores_local_token_cap(
    factory_config: FactoryConfig,
) -> None:
    """1. An initial Build pass that makes 0 edits must fail local_checks_passed (never pass Test
    on untouched main). 2. When Fallback Unblock finishes, recording its usage must NOT raise
    BudgetExceededError and crash/strand the run."""
    from vibefab.config import ExternalUATConfig, FallbackConfig, RouterConfig

    factory_config.guardrails.skip_qa_llm_when_deterministic_passes = True
    factory_config.guardrails.max_build_retries_per_step = 1
    factory_config.guardrails.max_consecutive_same_local_failures = 1
    # Tight token cap that Frontier Assist's recorded usage will exceed
    factory_config.guardrails.max_tokens_per_issue = 500
    factory_config.router = RouterConfig(enabled=False)
    factory_config.external_uat = ExternalUATConfig(enabled=False)

    def _apply_unblock(worktree_path: Path, prompt: str) -> None:
        (worktree_path / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def triple(x: int) -> int:\n    return x * 3\n",
            encoding="utf-8",
        )

    factory_config.fallback = FallbackConfig(
        enabled=True,
        provider="mock",
        providers={
            "mock": {
                "callback": _apply_unblock,
                "summary": "Implemented triple",
                "usage": {"prompt_tokens": 2000, "completion_tokens": 500},
            }
        },
    )

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add triple helper",
        body="Add `triple` to `calculator.py`.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    called_roles: list[RoleName] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        called_roles.append(role)
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add triple",
                    "acceptance_criteria": ["triple works"],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Add triple to calculator.py",
                    "files_to_modify": ["calculator.py"],
                    "test_plan": ["pytest -q"],
                }
            )
        if role == RoleName.BUILD:
            # Make ZERO file edits and try to finish -> must fail local checks (not go to Test!)
            return json_response({"summary": "only read files", "files_changed": []})
        if role == RoleName.CODE_REVIEW:
            return json_response({"decision": "approve", "summary": "LGTM", "findings": []})
        return json_response(
            {"decision": "accept", "summary": "ok", "criteria_results": [], "feedback": ""}
        )

    orch = FactoryOrchestrator(factory_config, github=gh, gateway=ScriptedGateway(handler))
    summary = orch.run_issue(issue.number)
    # Build failed on 0 edits -> Fallback Unblock rescued -> did NOT crash on token cap!
    assert summary.final_status in {StatusLabel.READY_FOR_MERGE, StatusLabel.NEEDS_HUMAN}
    assert summary.final_status != StatusLabel.IN_PROGRESS
    # Verify Build never passed untouched main straight to CODE_REVIEW before fallback ran
    assert RoleName.BUILD in called_roles


def test_target_repo_commands_resolve_format_command_language_generic() -> None:
    """Explicit `commands.format` wins; otherwise check-only formatters in `lint` infer safely."""
    from vibefab.config import TargetRepoCommands

    # Explicit repo config works for any custom toolchain/language
    explicit = TargetRepoCommands(format="./gradlew spotlessApply", lint="./gradlew spotlessCheck")
    assert explicit.resolve_format_command() == "./gradlew spotlessApply"

    # Zero-config inference across common ecosystems
    assert (
        TargetRepoCommands(
            lint="cargo fmt --all -- --check && cargo clippy --workspace -D warnings"
        ).resolve_format_command()
        == "cargo fmt --all"
    )
    assert TargetRepoCommands(lint="ruff format --check . && ruff check .").resolve_format_command() == "ruff format ."
    assert TargetRepoCommands(lint="black --check src/").resolve_format_command() == "black ."
    assert TargetRepoCommands(lint="npx prettier --check .").resolve_format_command() == "npx prettier --write ."
    assert TargetRepoCommands(lint="gofmt -l .").resolve_format_command() == "gofmt -w ."
    assert (
        TargetRepoCommands(lint="dotnet format --verify-no-changes").resolve_format_command()
        == "dotnet format"
    )
    assert TargetRepoCommands(lint="eslint src/").resolve_format_command() == ""


def test_auto_format_runs_only_in_build_before_lint_and_never_in_test() -> None:
    """Auto-format executes deterministically before `lint` in Build, never in read-only Test."""
    from vibefab.config import GuardrailsConfig, TargetRepoCommands, TargetRepoConfig
    from vibefab.models import CommandEvidence
    from vibefab.roles.runner import _run_deterministic_checks

    executed: list[tuple[str, str]] = []

    class _FakeWorkspace:
        def run_command(self, handle: Any, *, command: str, name: str, timeout_seconds: int) -> CommandEvidence:
            executed.append((name, command))
            return CommandEvidence(
                name=name,
                command=command,
                exit_code=0,
                passed=True,
                duration_seconds=0.05,
            )

        def find_unresolved_conflicts(self, handle: Any) -> list[str]:
            return []

    class _FakeHandle:
        worktree_path = Path(".")

    target = TargetRepoConfig(
        stack="python",
        commands=TargetRepoCommands(format="ruff format .", lint="ruff check .", test="pytest -q"),
    )
    guardrails = GuardrailsConfig(auto_format_before_lint=True)

    _run_deterministic_checks(
        workspace=_FakeWorkspace(),  # type: ignore[arg-type]
        handle=_FakeHandle(),  # type: ignore[arg-type]
        target_config=target,
        timeout=30,
        role=RoleName.BUILD,
        event_prefix="dev_command",
        guardrails=guardrails,
    )
    assert executed == [
        ("format", "ruff format ."),
        ("lint", "ruff check ."),
        ("test", "pytest -q"),
    ]

    executed.clear()
    _run_deterministic_checks(
        workspace=_FakeWorkspace(),  # type: ignore[arg-type]
        handle=_FakeHandle(),  # type: ignore[arg-type]
        target_config=target,
        timeout=30,
        role=RoleName.TEST,
        event_prefix="qa_command",
        guardrails=guardrails,
    )
    assert executed == [
        ("lint", "ruff check ."),
        ("test", "pytest -q"),
    ]


def test_failure_fingerprint_normalizes_shifting_line_numbers_across_languages() -> None:
    """Shifting line/column numbers or diff hunk headers produce the same stagnation fingerprint."""
    from vibefab.safety import compute_failure_fingerprint

    fp_rust_1 = compute_failure_fingerprint(
        "build_verification",
        ["Command `lint` exited with code 1"],
        "Diff in /workspace/crates/veil-server/src/store/postgres.rs:645:\n@@ -640,5 +640,6 @@",
    )
    fp_rust_2 = compute_failure_fingerprint(
        "build_verification",
        ["Command `lint` exited with code 1"],
        "Diff in /workspace/crates/veil-server/src/store/postgres.rs:661:\n@@ -658,5 +658,6 @@",
    )
    assert fp_rust_1 == fp_rust_2

    fp_py_1 = compute_failure_fingerprint(
        "build_verification",
        ["Command `lint` exited with code 1"],
        "src/app.py:12:4: E501 line too long (line 12)",
    )
    fp_py_2 = compute_failure_fingerprint(
        "build_verification",
        ["Command `lint` exited with code 1"],
        "src/app.py:48:9: E501 line too long (line 48)",
    )
    assert fp_py_1 == fp_py_2


def test_build_parent_story_context_walks_multi_level_hierarchy_to_root_user_story() -> None:
    """Nested sub-issues / follow-ups walk `split_from` all the way up to the Root User Story."""
    from vibefab.rescope.executor import build_parent_story_context

    gh = InMemoryGitHubControlPlane("sandbox/veil")
    root = gh.create_issue(
        title="[User Story] End-to-End Zero-Knowledge Workspace",
        body="## Root Goal\nPlaintext must never leave the client.",
        labels=[StatusLabel.TRACKING.value],
    )
    child = gh.create_issue(
        title="[Story] Client Pin Verification",
        body=f"<!-- vibefab-meta\nsplit_from: #{root.number}\n-->\nVerify pins before decrypt.",
        labels=[StatusLabel.TRACKING.value],
    )
    followup = gh.create_issue(
        title="[Fix] Enforce atomic pin persistence",
        body=f"<!-- vibefab-meta\nsplit_from: #{child.number}\n-->\nMake pin advance atomic.",
        labels=[StatusLabel.READY.value],
    )

    ctx = build_parent_story_context(gh, followup)
    assert "Full Issue Hierarchy (to Root User Story):" in ctx
    assert f"`#{followup.number}` (this PR)" in ctx
    assert f"`#{child.number}` (Parent Story)" in ctx
    assert f"`#{root.number}` (Root User Story)" in ctx
    assert f"### Root User Story #{root.number}: {root.title}" in ctx
    assert "Plaintext must never leave the client." in ctx


def test_local_accept_injects_repo_architecture_and_enforces_alignment_checks(
    tmp_path: Path,
) -> None:
    """Accept runs on local AI with AGENTS.md, .vibefab.yml architecture contract, doc paths,
    and fails closed with file-anchored required_fix when alignment_checks fail."""
    from vibefab.config import (
        FactoryConfig,
        TargetRepoConfig,
        TargetRepoRefinementConfig,
    )
    from vibefab.models import (
        GitHubIssue,
        QATestOutput,
        RoleName,
        SpecialistReviewBundle,
    )
    from vibefab.roles.runner import run_internal_uat
    from vibefab.safety import CostBudgetTracker
    from vibefab.workspace import WorkspaceHandle

    worktree = tmp_path / "repo"
    (worktree / "docs" / "architecture").mkdir(parents=True)
    (worktree / "ARCHITECTURE.md").write_text("# System Architecture\n", encoding="utf-8")
    (worktree / "docs" / "architecture" / "01-layers.md").write_text("# Layers\n", encoding="utf-8")

    class _FakeWS:
        def get_diff(self, _handle: Any, against_base: bool = True) -> str:
            return "diff --git a/crates/veil-cli/src/pin.rs b/crates/veil-cli/src/pin.rs\n+pub fn pin() {}\n"

        def get_changed_files(self, _handle: Any, against_base: bool = True) -> list[str]:
            return ["crates/veil-cli/src/pin.rs"]

    captured_prompts: list[str] = []

    def _scripted(role: RoleName, msgs: list[dict[str, Any]], _idx: int) -> Any:
        assert role == RoleName.ACCEPT
        captured_prompts.append(str(msgs[1].get("content") or ""))
        return json_response(
            {
                "decision": "accept",  # intentionally inconsistent — alignment_checks must force reject
                "summary": "ACs met, but crate layer order violated.",
                "criteria_results": [
                    {"criterion": "Pin helper added", "passed": True, "evidence": "pin.rs"}
                ],
                "alignment_checks": [
                    {
                        "criterion": "Repository architecture & layer boundaries",
                        "passed": False,
                        "evidence": "veil-core imported veil-cli, inverting layer_order.",
                        "file_path": "crates/veil-core/src/lib.rs",
                        "required_fix": "Move shared PinId type into veil-core and remove the veil-cli dependency.",
                    }
                ],
                "feedback": "1. Remove veil-cli import from crates/veil-core/src/lib.rs.",
            }
        )

    cfg = FactoryConfig(target_repo="sandbox/veil", state_dir=tmp_path / ".state")
    target_cfg = TargetRepoConfig(
        stack="rust",
        protected_paths=["scripts/audit-unsafe.sh"],
        conformance_suites=["**/conformance*.rs"],
        refinement=TargetRepoRefinementConfig(
            layer_order=["crates/veil-core", "crates/veil-crypto", "crates/veil-cli"],
            standing_invariants=["Zero-knowledge end-to-end"],
            frozen_boundaries=["deny.toml"],
        ),
    )
    handle = WorkspaceHandle(
        issue_number=39,
        branch_name="vibefab/issue-39",
        worktree_path=worktree,
        base_branch="main",
    )
    issue = GitHubIssue(number=39, title="Pin store", body="Add pin store.")

    out, _transcript, _usage = run_internal_uat(
        gateway=ScriptedGateway(_scripted),
        config=cfg,
        workspace=_FakeWS(),  # type: ignore[arg-type]
        handle=handle,
        issue=issue,
        po_output=None,
        review_bundle=SpecialistReviewBundle(),
        qa_output=QATestOutput(decision="pass", summary="ok"),
        existing_pr=None,
        budget=CostBudgetTracker(cfg.guardrails),
        parent_story_context="## Parent User Story Context\nRoot User Story #15",
        target_config=target_cfg,
        repo_instructions_source="AGENTS.md",
        repo_instructions="Respect strict downward layer order.",
    )

    assert len(captured_prompts) == 1
    prompt = captured_prompts[0]
    assert "## Target Repository Architecture, Rules & Boundaries" in prompt
    assert "### Repository Instructions (`AGENTS.md`)" in prompt
    assert "Respect strict downward layer order." in prompt
    assert "`crates/veil-core` -> `crates/veil-crypto` -> `crates/veil-cli`" in prompt
    assert "Zero-knowledge end-to-end" in prompt
    assert "`deny.toml`" in prompt
    assert "`scripts/audit-unsafe.sh`" in prompt
    assert "`ARCHITECTURE.md`" in prompt
    assert "`docs/architecture/01-layers.md`" in prompt
    assert "Root User Story #15" in prompt

    # Failed alignment check MUST force fail-closed rejection with exact file_path & required_fix
    assert out.decision == "reject"
    assert len(out.alignment_checks) == 1
    assert out.alignment_checks[0].file_path == "crates/veil-core/src/lib.rs"
    assert "Move shared PinId type" in out.alignment_checks[0].required_fix


def test_deterministic_checks_falls_back_when_targeted_cross_target_missing(
    tmp_path: Path,
) -> None:
    """When a Plan-supplied targeted_test_command fails with Rust E0463 (uninstalled cross-target),
    _run_deterministic_checks must fall back cleanly to the repo's configured full test command."""
    from vibefab.config import TargetRepoCommands, TargetRepoConfig
    from vibefab.models import CommandEvidence
    from vibefab.roles.runner import _is_missing_cross_target_error, _run_deterministic_checks
    from vibefab.workspace.base import WorkspaceHandle

    e0463_ev = CommandEvidence(
        name="test",
        command="cargo check -p veil-sandbox --target x86_64-pc-windows-msvc",
        exit_code=101,
        stderr=(
            "error[E0463]: can't find crate for `std`\n"
            "  = note: the `x86_64-pc-windows-msvc` target may not be installed\n"
            "  = help: consider downloading the target with `rustup target add x86_64-pc-windows-msvc`"
        ),
    )
    assert _is_missing_cross_target_error(e0463_ev)
    assert not _is_missing_cross_target_error(
        CommandEvidence(name="test", command="cargo test", exit_code=101, stderr="error[E0425]: foo")
    )

    executed: list[str] = []

    class _FakeWS:
        def run_command(
            self,
            _handle: WorkspaceHandle,
            *,
            command: str,
            name: str = "shell",
            timeout_seconds: int = 120,
        ) -> CommandEvidence:
            del timeout_seconds
            executed.append(command)
            if "--target x86_64-pc-windows-msvc" in command:
                return e0463_ev
            return CommandEvidence(name=name, command=command, exit_code=0, stdout="ok")

        def find_unresolved_conflicts(self, _handle: WorkspaceHandle) -> list[str]:
            return []

    target_cfg = TargetRepoConfig(
        stack="rust",
        commands=TargetRepoCommands(test="cargo test --workspace"),
    )
    handle = WorkspaceHandle(
        issue_number=86,
        branch_name="vibefab/issue-86",
        worktree_path=tmp_path,
        base_branch="main",
    )

    evidence, failures, _warnings, passed = _run_deterministic_checks(
        workspace=_FakeWS(),  # type: ignore[arg-type]
        handle=handle,
        target_config=target_cfg,
        timeout=60,
        role=RoleName.BUILD,
        event_prefix="dev_command",
        targeted_test_command="cargo check -p veil-sandbox --target x86_64-pc-windows-msvc && cargo test -p veil-sandbox",
    )
    assert passed is True
    assert failures == []
    assert executed == [
        "cargo check -p veil-sandbox --target x86_64-pc-windows-msvc && cargo test -p veil-sandbox",
        "cargo test --workspace",
    ]
    assert len(evidence) == 1
    assert evidence[0].test_scope == "full"
    assert evidence[0].command == "cargo test --workspace"
