"""Tests for surgical repair prompts, git no-regression retry ratchet, and post-edit focus guard."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response

from vibefab.config import FactoryConfig, GuardrailsConfig, RoleModelConfig
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.graph import _extract_upstream_review_feedback, score_verification_outcome
from vibefab.llm import LLMResponse, ToolCallRequest, run_bounded_tool_loop
from vibefab.models import CommandEvidence, RoleName, StatusLabel
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.safety import CostBudgetTracker
from vibefab.tools import WRITE_EXEC_TOOLS, WorkspaceToolbox
from vibefab.workspace.base import WorkspaceHandle
from vibefab.workspace.git_worktree import GitWorktreeRunner


def test_git_worktree_snapshot_and_restore_preserves_caches(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    runner = GitWorktreeRunner(clone_url=str(repo), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(issue_number=1, worktree_path=repo, branch_name="main", base_branch="main")

    # Good state: tracked edit + untracked helper + ephemeral cache file
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "helper.py").write_text("def ok(): return True\n", encoding="utf-8")
    cache_dir = repo / "target" / "debug"
    cache_dir.mkdir(parents=True)
    (cache_dir / "artifact.bin").write_text("cached\n", encoding="utf-8")

    head_before = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    snap = runner.snapshot_worktree(handle)
    assert len(snap) == 40
    # Snapshot must NOT create commits or alter HEAD
    head_after = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert head_after == head_before

    # Regressive retry: wrecks app.py, deletes helper.py, adds junk debug file
    (repo / "app.py").write_text("SYNTAX ERROR (((\n", encoding="utf-8")
    (repo / "helper.py").unlink()
    (repo / "junk_debug.py").write_text("print('debug')\n", encoding="utf-8")

    assert runner.restore_worktree(handle, snap) is True
    assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert (repo / "helper.py").read_text(encoding="utf-8") == "def ok(): return True\n"
    assert not (repo / "junk_debug.py").exists()
    # Ephemeral build cache must survive rollback!
    assert (cache_dir / "artifact.bin").read_text(encoding="utf-8") == "cached\n"


def test_score_verification_outcome_and_stale_feedback_stripping() -> None:
    rust_14_1 = score_verification_outcome(
        [
            CommandEvidence(
                name="test",
                command="cargo test",
                exit_code=101,
                stdout="test result: FAILED. 14 passed; 1 failed; 0 ignored;",
            )
        ],
        ["test failed"],
    )
    rust_4_11 = score_verification_outcome(
        [
            CommandEvidence(
                name="test",
                command="cargo test",
                exit_code=101,
                stdout="test result: FAILED. 4 passed; 11 failed; 0 ignored;",
            )
        ],
        ["test failed"],
    )
    rust_compile_err = score_verification_outcome(
        [
            CommandEvidence(
                name="lint",
                command="cargo clippy",
                exit_code=101,
                stderr="error: could not compile `veil-cli` due to 1 previous error",
            ),
            CommandEvidence(
                name="test",
                command="cargo test",
                exit_code=101,
                stderr="error[E0308]: mismatched types",
            ),
        ],
        ["lint failed", "test failed"],
    )
    assert rust_14_1[:3] > rust_4_11[:3] > rust_compile_err[:3]

    # Stale local verification blocks must be stripped; upstream review feedback must be kept.
    assert _extract_upstream_review_feedback("[Test Verification Gate Failed]\nold") == ""
    assert _extract_upstream_review_feedback("[Build Local Verification Failed]\nold") == ""
    assert _extract_upstream_review_feedback("[Regression Reverted]\nold") == ""
    assert (
        _extract_upstream_review_feedback(
            "[Build Local Verification Failed]\nnew\n\n## Previous Unresolved Feedback\n"
            "[Test Verification Gate Failed]\nstale test error"
        )
        == ""
    )
    assert (
        _extract_upstream_review_feedback(
            "[Build Local Verification Failed]\nnew\n\n## Previous Unresolved Feedback\n"
            "[code_review Rejected] Fix missing key check."
        )
        == "[code_review Rejected] Fix missing key check."
    )


def test_post_edit_focus_guard_blocks_read_spiral_after_first_edit(tmp_path: Path) -> None:
    (tmp_path / "src.txt").write_text(
        "alpha\nbeta\n" + "".join(f"line{i}\n" for i in range(30)),
        encoding="utf-8",
    )
    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=39, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    toolbox = WorkspaceToolbox(runner, handle, allowed_tools=WRITE_EXEC_TOOLS)

    saw_focus_guard = False

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal saw_focus_guard
        if idx == 0:
            # Make 1 early edit (previously unlocked unlimited reading forever!)
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="e0",
                        name="edit_file",
                        arguments={"path": "src.txt", "old_text": "alpha", "new_text": "ALPHA"},
                    )
                ]
            )
        if 1 <= idx <= 15:
            if any("ERROR [FOCUS GUARD]" in str(m.get("content", "")) for m in messages):
                saw_focus_guard = True
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="e1",
                            name="edit_file",
                            arguments={"path": "src.txt", "old_text": "beta", "new_text": "BETA"},
                        )
                    ]
                )
            # Vary start_line so we test Focus Guard (not duplicate-call Loop Detector)
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id=f"r{idx}",
                        name="read_file",
                        arguments={"path": "src.txt", "start_line": idx, "end_line": idx + 2},
                    )
                ]
            )
        return json_response({"ok": True})

    gateway = ScriptedGateway(handler)
    budget = CostBudgetTracker(GuardrailsConfig())
    run_bounded_tool_loop(
        gateway=gateway,
        role=RoleName.BUILD,
        model_config=RoleModelConfig(max_tool_steps=20),
        system_prompt="Edit.",
        user_prompt="Fix src.txt.",
        budget=budget,
        toolbox=toolbox,
    )
    assert saw_focus_guard is True
    assert "BETA" in (tmp_path / "src.txt").read_text(encoding="utf-8")


def test_surgical_prompt_and_git_regression_rollback_on_retry(
    factory_config: FactoryConfig,
) -> None:
    """When retry 1 regresses passing tests (syntax error / more failures), VibeFab reverts
    via git to the prior best snapshot, uses the compact surgical repair prompt, and lets
    retry 2 fix the bug cleanly from the restored state."""
    factory_config.router.enabled = True
    factory_config.router.frontier_plan_enabled = False
    factory_config.router.local_auto_merge_enabled = False
    factory_config.guardrails.max_build_retries_per_step = 4
    factory_config.fallback.enabled = False

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="[Story] Add subtract helper",
        body="Add subtract(a, b) to calculator.py and test it.",
        labels=[StatusLabel.READY.value, "story", "priority:P1"],
    )

    build_attempt = 0
    seen_prompts: list[str] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal build_attempt
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add subtract",
                    "acceptance_criteria": ["subtract works"],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Add subtract to calculator.py",
                    "files_to_modify": ["calculator.py", "test_subtract.py"],
                    "test_plan": ["pytest -q"],
                }
            )
        if role == RoleName.BUILD:
            if len(messages) == 2:
                build_attempt += 1
                seen_prompts.append(str(messages[1].get("content", "")))
                if build_attempt == 1:
                    # Attempt 1: 1 passing test + 1 failing test (baseline: 1 passed, 1 failed)
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="b1_a",
                                name="write_file",
                                arguments={
                                    "path": "calculator.py",
                                    "content": (
                                        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                                        "def subtract(a: int, b: int) -> int:\n    return a + b  # bug\n"
                                    ),
                                },
                            ),
                            ToolCallRequest(
                                id="b1_b",
                                name="write_file",
                                arguments={
                                    "path": "test_subtract.py",
                                    "content": (
                                        "from calculator import add, subtract\n\n"
                                        "def test_add_ok() -> None:\n    assert add(2, 3) == 5\n\n"
                                        "def test_sub_bug() -> None:\n    assert subtract(5, 2) == 3\n"
                                    ),
                                },
                            ),
                        ]
                    )
                if build_attempt == 2:
                    # Attempt 2 (surgical retry): introduces a syntax regression (0 tests run!)
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="b2",
                                name="write_file",
                                arguments={
                                    "path": "calculator.py",
                                    "content": "def broken( syntax error\n",
                                },
                            )
                        ]
                    )
                # Attempt 3: worktree was rolled back via git! Edit the restored `return a + b  # bug` line.
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="b3",
                            name="edit_file",
                            arguments={
                                "path": "calculator.py",
                                "old_text": "return a + b  # bug",
                                "new_text": "return a - b",
                            },
                        )
                    ]
                )
            return json_response(
                {
                    "summary": f"Attempt {build_attempt} summary",
                    "files_changed": ["calculator.py", "test_subtract.py"],
                }
            )
        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "All tests pass"})
        if role == RoleName.CODE_REVIEWER:
            return json_response({"decision": "approve", "summary": "LGTM"})
        if role == RoleName.ACCEPT:
            return json_response({"decision": "accept", "summary": "Accepted"})
        raise AssertionError(f"Unexpected role {role}")

    orch = FactoryOrchestrator(factory_config, github=gh, gateway=ScriptedGateway(handler))
    summary = orch.run_issue(issue.number)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert build_attempt == 3
    # Attempt 1 got the full greenfield Architect Plan
    assert "## Architect Plan" in seen_prompts[0]
    # Attempt 2 got the compact Surgical Repair Mode prompt (failure at top, no Architect Plan dump!)
    assert "## Active Failure to Fix (Targeted Repair Mode" in seen_prompts[1]
    assert "## Architect Plan" not in seen_prompts[1]
    assert "## Issue-Specific Build Brief" not in seen_prompts[1]
    assert seen_prompts[1].index("## Active Failure to Fix") < seen_prompts[1].index("## Existing Worktree State")
    # Attempt 3 got [Regression Reverted] AND successfully applied `edit_file` against the restored baseline!
    assert "[Regression Reverted]" in seen_prompts[2]
    assert "known-good commit" in seen_prompts[2]
    assert "## Architect Plan" not in seen_prompts[2]

    # Verify Publish squashed all intermediate `wip(retry):` state commits into 1 clean `feat:` commit!
    assert factory_config.repo_clone_url is not None
    final_log = subprocess.run(
        [
            "git",
            "--git-dir",
            factory_config.repo_clone_url,
            "log",
            "--format=%s",
            f"main..refs/heads/{summary.branch_name}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    final_subjects = [s.strip() for s in final_log.stdout.splitlines() if s.strip()]
    assert len(final_subjects) == 1
    assert final_subjects[0].startswith("feat: implement #1")


def test_push_checkpoints_to_remote_and_squash_force_with_lease_on_publish(
    factory_config: FactoryConfig,
    tmp_path: Path,
) -> None:
    """Multi-step checkpoints push to remote as each step passes, and Publish squashes
    and pushes with `--force-with-lease` into a single clean PR commit."""
    factory_config.router.enabled = True
    factory_config.router.multi_step_build_enabled = True
    factory_config.router.frontier_plan_enabled = False
    factory_config.router.local_auto_merge_enabled = False
    factory_config.guardrails.push_checkpoints_to_remote = True

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="[Story] Push step checkpoints test",
        body="Add mul in step 1 and div in step 2.",
        labels=[StatusLabel.READY.value, "story", "priority:P1"],
    )

    remote_subjects_mid_build: list[str] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Two steps",
                    "acceptance_criteria": ["mul and div work"],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Two steps",
                    "files_to_modify": ["calculator.py", "extra_math.py"],
                    "test_plan": ["pytest -q"],
                    "build_steps": [
                        {
                            "step_id": "step-1-mul",
                            "title": "Add mul",
                            "goal": "Add mul to calculator.py",
                            "files_to_modify": ["calculator.py"],
                            "targeted_test_command": "pytest -q",
                            "estimated_loc": 20,
                        },
                        {
                            "step_id": "step-2-div",
                            "title": "Add extra_math",
                            "goal": "Add div to extra_math.py",
                            "files_to_modify": ["extra_math.py"],
                            "targeted_test_command": "pytest -q",
                            "estimated_loc": 20,
                        },
                    ],
                }
            )
        if role == RoleName.BUILD:
            user_text = str(messages[1].get("content", ""))
            if "### Active Step: ▶ `step-1-mul`" in user_text:
                if len(messages) == 2:
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="s1",
                                name="write_file",
                                arguments={
                                    "path": "calculator.py",
                                    "content": (
                                        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                                        "def mul(a: int, b: int) -> int:\n    return a * b\n"
                                    ),
                                },
                            )
                        ]
                    )
                return json_response({"summary": "step 1 ok", "files_changed": ["calculator.py"]})

            if "### Active Step: ▶ `step-2-div`" in user_text:
                if len(messages) == 2:
                    # Verify Step 1's checkpoint was ALREADY pushed to origin!
                    assert factory_config.repo_clone_url is not None
                    log_proc = subprocess.run(
                        [
                            "git",
                            "--git-dir",
                            factory_config.repo_clone_url,
                            "log",
                            "--format=%s",
                            "main..refs/heads/vibefab/issue-1-story-push-step-checkpoints-test",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    remote_subjects_mid_build.extend(
                        s.strip() for s in log_proc.stdout.splitlines() if s.strip()
                    )
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="s2",
                                name="write_file",
                                arguments={
                                    "path": "extra_math.py",
                                    "content": "def div(a: float, b: float) -> float:\n    return a / b\n",
                                },
                            )
                        ]
                    )
                return json_response({"summary": "step 2 ok", "files_changed": ["extra_math.py"]})
        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "Tests pass"})
        if role == RoleName.CODE_REVIEWER:
            return json_response({"decision": "approve", "summary": "LGTM"})
        if role == RoleName.ACCEPT:
            return json_response({"decision": "accept", "summary": "Accepted"})
        raise AssertionError(f"Unexpected role {role}")

    orch = FactoryOrchestrator(factory_config, github=gh, gateway=ScriptedGateway(handler))
    summary = orch.run_issue(issue.number)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    # Step 1 checkpoint was pushed to remote BEFORE Step 2 even started!
    assert any(s.startswith("wip(step-1/2):") for s in remote_subjects_mid_build)

    # After Publish, remote branch was squashed and force-with-lease pushed to 1 clean commit!
    assert factory_config.repo_clone_url is not None
    final_log = subprocess.run(
        [
            "git",
            "--git-dir",
            factory_config.repo_clone_url,
            "log",
            "--format=%s",
            f"main..refs/heads/{summary.branch_name}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    final_subjects = [s.strip() for s in final_log.stdout.splitlines() if s.strip()]
    assert len(final_subjects) == 1
    assert final_subjects[0].startswith("feat: implement #1")

