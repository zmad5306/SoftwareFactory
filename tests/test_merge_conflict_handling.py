"""Unit and end-to-end tests for tiered local-first merge-conflict handling and retry plateau guard."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response, push_main_commit

from vibefab.config import (
    FactoryConfig,
    TargetRepoCommands,
    TargetRepoConfig,
    TargetRepoRefinementConfig,
)
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.graph import (
    FactoryGraphState,
    PipelineContext,
    _apply_retry_regression_ratchet,
    _clear_retry_ratchet_state,
)
from vibefab.llm import LLMResponse, ToolCallRequest
from vibefab.models import (
    ArchitectOutput,
    CommandEvidence,
    DeveloperOutput,
    GitHubIssue,
    MergeConflictFile,
    MergeConflictInfo,
    ParsedIssueMetadata,
    RoleName,
    StatusLabel,
)
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.roles.runner import _format_conflict_block, run_developer
from vibefab.router import evaluate_plan_route, is_heavy_merge_conflict
from vibefab.safety import CostBudgetTracker
from vibefab.workspace.base import WorkspaceHandle
from vibefab.workspace.git_worktree import (
    GitWorktreeRunner,
    count_conflict_hunks_and_lines,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ok_plan(files: list[str] | None = None) -> LLMResponse:
    return json_response(
        {
            "decision": "proceed",
            "plan_summary": "Apply targeted rework on clean branch.",
            "files_to_modify": files or ["calculator.py", "test_calculator.py"],
            "test_plan": ["pytest -q"],
        }
    )


def _ok_qa() -> LLMResponse:
    return json_response({"decision": "pass", "summary": "All tests pass"})


def _ok_review() -> LLMResponse:
    return json_response({"decision": "approve", "summary": "LGTM", "findings": []})


def _ok_accept() -> LLMResponse:
    return json_response({"decision": "accept", "summary": "Accepted"})


def _git_subjects(repo_dir: Path, rev_range: str) -> list[str]:
    proc = subprocess.run(
        ["git", "log", "--format=%s", rev_range],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=True,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# 1. zdiff3 capture, full-file hunk/line counts (>8KB), & Tier-0 lockfiles
# ---------------------------------------------------------------------------


def test_zdiff3_markers_and_full_file_hunk_counting_beyond_8kb(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, seed = disposable_repo
    # Create a >10KB file on main with 3 separated sections so hunks appear past the 8000-char snippet.
    padding = ("# padding line to exceed eight kilobytes of text\n") * 120
    base_content = (
        "SECTION_A = 'base_a'\n"
        + padding
        + "SECTION_B = 'base_b'\n"
        + padding
        + "SECTION_C = 'base_c'\n"
    )
    assert len(base_content) > 10_000
    push_main_commit(seed, {"big_module.py": base_content}, message="feat: add big_module")

    runner = GitWorktreeRunner(
        clone_url=str(origin),
        workspaces_dir=tmp_path / "workspaces",
        repo_slug="sandbox/big",
    )
    handle = runner.prepare_issue_workspace(
        issue_number=1,
        branch_name="vibefab/issue-1-big",
        base_branch="main",
        is_rework=False,
    )
    (handle.worktree_path / "big_module.py").write_text(
        "SECTION_A = 'branch_a'\n"
        + padding
        + "SECTION_B = 'branch_b'\n"
        + padding
        + "SECTION_C = 'branch_c'\n",
        encoding="utf-8",
    )
    assert runner.commit_all(handle, "feat: branch edits to big_module") is True
    runner.push_branch(handle)
    runner.cleanup_workspace(handle)

    push_main_commit(
        seed,
        {
            "big_module.py": (
                "SECTION_A = 'main_a'\n"
                + padding
                + "SECTION_B = 'main_b'\n"
                + padding
                + "SECTION_C = 'main_c'\n"
            )
        },
        message="feat: main edits to big_module",
    )

    rework_handle = runner.prepare_issue_workspace(
        issue_number=1,
        branch_name="vibefab/issue-1-big",
        base_branch="main",
        is_rework=True,
    )
    ci = rework_handle.conflict_info
    assert ci is not None
    assert ci.has_conflicts
    assert ci.file_count == 1
    cf = ci.conflicting_files[0]
    assert cf.path == "big_module.py"
    # zdiff3 includes the common ancestor marker `|||||||` alongside `<<<<<<<` / `=======` / `>>>>>>>`.
    assert "<<<<<<<" in cf.content_snippet
    assert "|||||||" in cf.content_snippet
    assert "SECTION_A = 'base_a'" in cf.content_snippet
    # Snippet is capped at 8000 chars, yet all 3 hunks across the >10KB file are counted accurately!
    assert len(cf.content_snippet) <= 8000
    assert cf.hunk_count == 3
    assert cf.conflict_lines >= 18
    assert ci.total_hunks == 3
    assert ci.total_conflict_lines == cf.conflict_lines
    # Also verify standalone helper matches.
    full_text = (rework_handle.worktree_path / "big_module.py").read_text(encoding="utf-8")
    assert count_conflict_hunks_and_lines(full_text) == (3, cf.conflict_lines)
    runner.cleanup_workspace(rework_handle)


def test_tier0_pure_lockfile_conflict_auto_resolves_cleanly(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, seed = disposable_repo
    push_main_commit(
        seed,
        {"Cargo.lock": "version = 3\n[[package]]\nname = 'demo'\nversion = '0.1.0'\n"},
        message="chore: add Cargo.lock",
    )

    runner = GitWorktreeRunner(
        clone_url=str(origin),
        workspaces_dir=tmp_path / "workspaces",
        repo_slug="sandbox/lock-only",
    )
    handle = runner.prepare_issue_workspace(
        issue_number=2,
        branch_name="vibefab/issue-2-lock",
        base_branch="main",
        is_rework=False,
    )
    (handle.worktree_path / "Cargo.lock").write_text(
        "version = 3\n[[package]]\nname = 'demo'\nversion = '0.2.0-branch'\n",
        encoding="utf-8",
    )
    assert runner.commit_all(handle, "feat: bump branch lock") is True
    runner.push_branch(handle)
    runner.cleanup_workspace(handle)

    push_main_commit(
        seed,
        {"Cargo.lock": "version = 3\n[[package]]\nname = 'demo'\nversion = '0.2.0-main'\n"},
        message="chore: bump main lock",
    )

    rework_handle = runner.prepare_issue_workspace(
        issue_number=2,
        branch_name="vibefab/issue-2-lock",
        base_branch="main",
        is_rework=True,
    )
    # Pure mechanical lockfile conflict resolved deterministically -> conflict_info is None!
    assert rework_handle.conflict_info is None
    assert runner.find_unresolved_conflicts(rework_handle) == []
    assert "0.2.0-main" in (rework_handle.worktree_path / "Cargo.lock").read_text(encoding="utf-8")
    assert not runner._merge_in_progress(rework_handle)
    runner.cleanup_workspace(rework_handle)


def test_tier0_mixed_lockfile_and_code_conflict_keeps_only_code(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, seed = disposable_repo
    push_main_commit(
        seed,
        {"package-lock.json": '{"name": "demo", "version": "1.0.0"}\n'},
        message="chore: add package-lock.json",
    )

    runner = GitWorktreeRunner(
        clone_url=str(origin),
        workspaces_dir=tmp_path / "workspaces",
        repo_slug="sandbox/lock-mixed",
    )
    handle = runner.prepare_issue_workspace(
        issue_number=3,
        branch_name="vibefab/issue-3-mixed",
        base_branch="main",
        is_rework=False,
    )
    (handle.worktree_path / "package-lock.json").write_text(
        '{"name": "demo", "version": "1.1.0-branch"}\n', encoding="utf-8"
    )
    (handle.worktree_path / "calculator.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8",
    )
    assert runner.commit_all(handle, "feat: add mul and update lock") is True
    runner.push_branch(handle)
    runner.cleanup_workspace(handle)

    push_main_commit(
        seed,
        {
            "package-lock.json": '{"name": "demo", "version": "1.1.0-main"}\n',
            "calculator.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n",
        },
        message="feat: add sub and update lock on main",
    )

    rework_handle = runner.prepare_issue_workspace(
        issue_number=3,
        branch_name="vibefab/issue-3-mixed",
        base_branch="main",
        is_rework=True,
    )
    ci = rework_handle.conflict_info
    assert ci is not None
    assert ci.auto_resolved_files == ["package-lock.json"]
    assert [cf.path for cf in ci.conflicting_files] == ["calculator.py"]
    assert ci.total_hunks == 1
    assert "1.1.0-main" in (rework_handle.worktree_path / "package-lock.json").read_text(encoding="utf-8")
    assert runner.find_unresolved_conflicts(rework_handle) == ["calculator.py"]
    runner.cleanup_workspace(rework_handle)


# ---------------------------------------------------------------------------
# 2. Clear stale conflict_info & guard run_developer() against stale prompts
# ---------------------------------------------------------------------------


def test_stale_conflict_info_cleared_after_build_retry_and_omitted_in_next_prompt(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    """When Build retry 1 resolves conflict markers but fails a unit test, VibeFab commits
    `wip(merge-sync)`, clears `ctx.handle.conflict_info = None`, and retry 2 receives
    ZERO stale conflict blocks (and cleanly enters Targeted Verification Repair mode)."""
    _, seed = disposable_repo
    factory_config.router.enabled = True
    factory_config.router.frontier_plan_enabled = False
    factory_config.router.local_auto_merge_enabled = False
    # Disable pre-Plan resolve_conflicts tiers so Build itself resolves the conflict on retry 1.
    factory_config.router.conflict_local_max_retries = 0
    factory_config.router.conflict_frontier_assist_enabled = False
    factory_config.fallback.enabled = False
    factory_config.guardrails.max_build_retries_per_step = 4

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add multiply with conflict recovery",
        body="Implement multiply(a, b) and test it.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    # Seed PR branch via initial run.
    def pass1_handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.SPEC:
            return json_response(
                {"decision": "proceed", "summary": "Add multiply", "acceptance_criteria": ["multiply"]}
            )
        if role == RoleName.PLAN:
            return _ok_plan()
        if role == RoleName.BUILD:
            if len(messages) == 2:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="s1",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef multiply(a: int, b: int) -> int:\n    return a * b\n",
                            },
                        )
                    ]
                )
            return json_response({"summary": "done", "files_changed": ["calculator.py"]})
        if role == RoleName.TEST:
            return _ok_qa()
        if role == RoleName.CODE_REVIEW:
            return _ok_review()
        return _ok_accept()

    orch1 = FactoryOrchestrator(factory_config, github=gh, gateway=ScriptedGateway(pass1_handler))
    res1 = orch1.run_issue(issue.number)
    assert res1.final_status == StatusLabel.READY_FOR_MERGE

    # Land conflicting commit on main.
    push_main_commit(
        seed,
        {
            "calculator.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef subtract(a: int, b: int) -> int:\n    return a - b\n"
        },
        message="feat: add subtract on main",
    )
    gh.add_pr_comment(100, body="Fix multiply edge case", author="reviewer")
    gh.set_status_label(issue.number, StatusLabel.CHANGES_REQUESTED)

    build_prompts: list[str] = []
    build_attempts = 0
    seen_events: list[dict[str, Any]] = []

    def pass2_handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal build_attempts
        if role == RoleName.PLAN:
            return _ok_plan()
        if role == RoleName.BUILD:
            if len(messages) == 2:
                build_attempts += 1
                build_prompts.append(str(messages[1].get("content", "")))
                if build_attempts == 1:
                    # Attempt 1: resolves ALL conflict markers cleanly, but leaves a failing test!
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="r1_a",
                                name="write_file",
                                arguments={
                                    "path": "calculator.py",
                                    "content": (
                                        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                                        "def subtract(a: int, b: int) -> int:\n    return a - b\n\n"
                                        "def multiply(a: int, b: int) -> int:\n    return a + b  # bug\n"
                                    ),
                                },
                            ),
                            ToolCallRequest(
                                id="r1_b",
                                name="write_file",
                                arguments={
                                    "path": "test_calculator.py",
                                    "content": (
                                        "from calculator import add, multiply, subtract\n\n"
                                        "def test_all() -> None:\n"
                                        "    assert add(1, 2) == 3\n"
                                        "    assert subtract(5, 2) == 3\n"
                                        "    assert multiply(3, 4) == 12\n"
                                    ),
                                },
                            ),
                        ]
                    )
                # Attempt 2: fixes the unit test bug on the conflict-free branch.
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="r2",
                            name="edit_file",
                            arguments={
                                "path": "calculator.py",
                                "old_text": "return a + b  # bug",
                                "new_text": "return a * b",
                            },
                        )
                    ]
                )
            return json_response({"summary": f"attempt {build_attempts}", "files_changed": ["calculator.py"]})
        if role == RoleName.TEST:
            return _ok_qa()
        if role == RoleName.CODE_REVIEW:
            return _ok_review()
        return _ok_accept()

    orch2 = FactoryOrchestrator(
        factory_config,
        github=gh,
        gateway=ScriptedGateway(pass2_handler),
        on_event=seen_events.append,
    )
    res2 = orch2.run_issue(issue.number)

    assert res2.final_status == StatusLabel.READY_FOR_MERGE
    assert build_attempts == 2
    # Retry 1 saw the active conflict markers.
    assert "## Active Merge Conflicts to Resolve" in build_prompts[0]
    assert "<<<<<<<" in build_prompts[0]
    # Retry 2 NEVER received stale conflict blocks and entered Targeted Verification Repair mode!
    assert "## Active Merge Conflicts to Resolve" not in build_prompts[1]
    assert "<<<<<<<" not in build_prompts[1]
    assert "Targeted Verification Repair" in build_prompts[1]
    # Event confirms conflict_info was cleared + checkpointed immediately after retry 1.
    cleared_events = [e for e in seen_events if e.get("type") == "merge_conflicts_cleared"]
    assert len(cleared_events) == 1
    assert cleared_events[0]["checkpoint_committed"] is True


def test_run_developer_guards_against_stale_conflict_info_when_disk_is_clean(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "test_app.py").write_text("from app import VALUE\ndef test_v(): assert VALUE == 2\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@local"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(issue_number=1, worktree_path=tmp_path, branch_name="b", base_branch="main")
    cfg = FactoryConfig(target_repo="sandbox/stale")
    target_cfg = TargetRepoConfig(stack="python", commands=TargetRepoCommands(test="pytest -q"))
    stale_ci = MergeConflictInfo(
        base_branch="main",
        conflicting_files=[MergeConflictFile(path="app.py", content_snippet="<<<<<<< HEAD\nold\n=======\nnew\n>>>>>>> main", hunk_count=1, conflict_lines=5)],
    )
    captured_prompts: list[str] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if len(messages) == 2:
            captured_prompts.append(str(messages[1].get("content", "")))
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="w1",
                        name="write_file",
                        arguments={"path": "app.py", "content": "VALUE = 2\n"},
                    )
                ]
            )
        return json_response({"summary": "updated", "files_changed": ["app.py"], "local_checks_passed": True})

    out, _, _ = run_developer(
        gateway=ScriptedGateway(handler),
        config=cfg,
        workspace=runner,
        handle=handle,
        target_config=target_cfg,
        issue=GitHubIssue(number=1, title="Update VALUE", body="Set VALUE = 2"),
        po_output=None,
        architect_output=ArchitectOutput(decision="proceed", files_to_modify=["app.py"]),
        conflict_info=stale_ci,
        rework_feedback="",
        rework_cycle=0,
        budget=CostBudgetTracker(cfg.guardrails),
    )
    assert out.local_checks_passed is True
    assert captured_prompts
    assert "## Active Merge Conflicts to Resolve" not in captured_prompts[0]
    assert "<<<<<<<" not in captured_prompts[0]
    assert _format_conflict_block(None) == "None."
    assert _format_conflict_block(MergeConflictInfo()) == "None."


# ---------------------------------------------------------------------------
# 3. Tier-1 Local vs Tier-2 Scoped Frontier Conflict Resolution Transitions
# ---------------------------------------------------------------------------


def _seed_conflicting_pr_rework(
    factory_config: FactoryConfig,
    seed: Path,
    *,
    num_files: int = 1,
    hunks_per_file: int = 1,
    branch_slug: str = "rework-story-with-merge-conflicts",
) -> tuple[InMemoryGitHubControlPlane, GitHubIssue]:
    """Create a repo with `num_files` code files, run pass-1 to open PR #100, then land
    divergent edits on `main` producing `num_files * hunks_per_file` conflicts and flip
    the issue to `status:changes-requested`."""
    padding = ("# filler context line\n") * 20
    base_files: dict[str, str] = {}
    branch_files: dict[str, str] = {}
    main_files: dict[str, str] = {}
    for fi in range(num_files):
        fname = "calculator.py" if fi == 0 else f"mod_{fi}.py"
        base_chunks = []
        branch_chunks = []
        main_chunks = []
        for hi in range(hunks_per_file):
            base_chunks.append(f"def fn_{fi}_{hi}() -> int:\n    return {hi}\n")
            branch_chunks.append(f"def fn_{fi}_{hi}() -> int:\n    return {hi + 100}\n")
            main_chunks.append(f"def fn_{fi}_{hi}() -> int:\n    return {hi + 200}\n")
        base_files[fname] = padding.join(base_chunks)
        branch_files[fname] = padding.join(branch_chunks)
        main_files[fname] = padding.join(main_chunks)

    if "calculator.py" in base_files:
        base_files["calculator.py"] = "def add(a: int, b: int) -> int:\n    return a + b\n\n" + base_files["calculator.py"]
        branch_files["calculator.py"] = "def add(a: int, b: int) -> int:\n    return a + b\n\n" + branch_files["calculator.py"]
        main_files["calculator.py"] = "def add(a: int, b: int) -> int:\n    return a + b\n\n" + main_files["calculator.py"]

    push_main_commit(seed, base_files, message="feat: seed base modules")

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Rework story with merge conflicts",
        body="Ensure rework_marker() returns 'reworked'.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    # Create PR branch directly via GitWorktreeRunner so pass-1 is instant and deterministic.
    assert factory_config.repo_clone_url is not None
    ws = GitWorktreeRunner(
        clone_url=factory_config.repo_clone_url,
        workspaces_dir=factory_config.workspaces_dir,
        repo_slug=factory_config.target_repo,
    )
    branch_name = f"vibefab/issue-{issue.number}-{branch_slug}"
    h = ws.prepare_issue_workspace(
        issue_number=issue.number,
        branch_name=branch_name,
        base_branch="main",
        is_rework=False,
    )
    for fname, content in branch_files.items():
        (h.worktree_path / fname).write_text(content, encoding="utf-8")
    ws.commit_all(h, "feat: initial PR branch edits")
    ws.push_branch(h)
    ws.cleanup_workspace(h)

    pr = gh.open_or_update_pr(
        head_branch=branch_name,
        base_branch="main",
        title=f"[Factory #{issue.number}] {issue.title}",
        body="Initial PR body",
    )
    gh.add_pr_comment(pr.number, body="Please add `rework_marker() -> str` returning `'reworked'`.", author="reviewer")
    gh.set_status_label(issue.number, StatusLabel.CHANGES_REQUESTED)

    push_main_commit(seed, main_files, message="feat: sibling PR landed on main")
    return gh, issue


def test_tier1_light_conflict_stays_100_percent_local_and_hands_off_to_build(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    _, seed = disposable_repo
    factory_config.router.enabled = True
    factory_config.router.frontier_plan_enabled = False
    factory_config.router.local_auto_merge_enabled = False
    factory_config.router.conflict_local_max_files = 3
    factory_config.router.conflict_local_max_hunks = 20
    factory_config.router.conflict_local_max_retries = 2
    factory_config.router.conflict_frontier_assist_enabled = True
    frontier_called = False

    def _mock_frontier_cb(wt: Path, prompt: str) -> None:
        nonlocal frontier_called
        frontier_called = True

    factory_config.fallback.enabled = True
    factory_config.fallback.provider = "mock"
    factory_config.fallback.providers["mock"] = {"callback": _mock_frontier_cb}

    gh, issue = _seed_conflicting_pr_rework(factory_config, seed, num_files=1, hunks_per_file=2)

    local_resolver_calls = 0
    local_build_calls = 0
    plan_saw_conflicts = False

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal local_resolver_calls, local_build_calls, plan_saw_conflicts
        if role == RoleName.PLAN:
            prompt = str(messages[-1].get("content", ""))
            plan_saw_conflicts = "<<<<<<<" in prompt
            return _ok_plan(["calculator.py"])
        if role == RoleName.BUILD:
            prompt = str(messages[1].get("content", "")) if len(messages) > 1 else ""
            if "Merge Conflict Resolution" in prompt:
                if len(messages) == 2:
                    local_resolver_calls += 1
                    assert "|||||||" in prompt  # zdiff3 context provided to local worker!
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="t1_fix",
                                name="write_file",
                                arguments={
                                    "path": "calculator.py",
                                    "content": (
                                        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                                        "def fn_0_0() -> int:\n    return 300\n\n"
                                        "def fn_0_1() -> int:\n    return 301\n"
                                    ),
                                },
                            )
                        ]
                    )
                return json_response(
                    {"summary": "Resolved 2 hunks cleanly", "files_changed": ["calculator.py"], "conflicts_resolved": True}
                )
            if len(messages) == 2:
                local_build_calls += 1
                assert "<<<<<<<" not in prompt
                assert "## Active Merge Conflicts to Resolve" not in prompt
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="b1_rework",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                                    "def fn_0_0() -> int:\n    return 300\n\n"
                                    "def fn_0_1() -> int:\n    return 301\n\n"
                                    "def rework_marker() -> str:\n    return 'reworked'\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response({"summary": "Added rework_marker", "files_changed": ["calculator.py"]})
        if role == RoleName.TEST:
            return _ok_qa()
        if role == RoleName.CODE_REVIEW:
            return _ok_review()
        return _ok_accept()

    orch = FactoryOrchestrator(factory_config, github=gh, gateway=ScriptedGateway(handler))
    summary = orch.run_issue(issue.number)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert frontier_called is False
    assert local_resolver_calls == 1
    assert local_build_calls == 1
    assert plan_saw_conflicts is False
    # Verify wip(merge-sync) commit exists on the remote branch history.
    assert factory_config.repo_clone_url is not None
    subjects = _git_subjects(Path(factory_config.repo_clone_url), f"main..refs/heads/{summary.branch_name}")
    assert any(s.startswith("wip(merge-sync):") for s in subjects)


def test_tier2_heavy_conflict_uses_scoped_frontier_then_hands_back_to_local_build(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    """Heavy conflict (4 files > conflict_local_max_files=3) skips Tier 1, invokes scoped
    Frontier conflict assist, commits wip(merge-sync), clears conflict_info, and hands
    control back to local Plan -> Build (NOT a full Frontier rewrite)."""
    _, seed = disposable_repo
    factory_config.router.enabled = True
    factory_config.router.frontier_plan_enabled = False
    factory_config.router.local_auto_merge_enabled = False
    factory_config.router.conflict_local_max_files = 3
    factory_config.router.conflict_local_max_hunks = 20
    factory_config.router.conflict_frontier_assist_enabled = True

    frontier_prompts: list[str] = []

    def _scoped_frontier_resolve(wt: Path, prompt: str) -> None:
        frontier_prompts.append(prompt)
        # Reconcile all 4 conflicting files ONLY — do NOT add rework_marker()!
        (wt / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\ndef fn_0_0() -> int:\n    return 300\n",
            encoding="utf-8",
        )
        for fi in (1, 2, 3):
            (wt / f"mod_{fi}.py").write_text(
                f"def fn_{fi}_0() -> int:\n    return {300 + fi}\n",
                encoding="utf-8",
            )

    factory_config.fallback.enabled = True
    factory_config.fallback.provider = "mock"
    factory_config.fallback.model = "gemini-helium"
    factory_config.fallback.providers["mock"] = {
        "callback": _scoped_frontier_resolve,
        "summary": "Reconciled 4 conflicting files cleanly.",
    }

    gh, issue = _seed_conflicting_pr_rework(factory_config, seed, num_files=4, hunks_per_file=1)

    local_resolver_calls = 0
    local_build_calls = 0
    plan_prompts: list[str] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal local_resolver_calls, local_build_calls
        if role == RoleName.PLAN:
            plan_prompts.append(str(messages[-1].get("content", "")))
            return _ok_plan(["calculator.py"])
        if role == RoleName.BUILD:
            prompt = str(messages[1].get("content", "")) if len(messages) > 1 else ""
            if "Merge Conflict Resolution" in prompt:
                local_resolver_calls += 1
                raise AssertionError("Heavy conflict should skip Tier-1 local resolver!")
            if len(messages) == 2:
                local_build_calls += 1
                assert "<<<<<<<" not in prompt
                assert "## Active Merge Conflicts to Resolve" not in prompt
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="local_rework",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                                    "def fn_0_0() -> int:\n    return 300\n\n"
                                    "def rework_marker() -> str:\n    return 'reworked'\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response({"summary": "Local qwen4 completed rework", "files_changed": ["calculator.py"]})
        if role == RoleName.TEST:
            return _ok_qa()
        if role == RoleName.CODE_REVIEW:
            return _ok_review()
        return _ok_accept()

    orch = FactoryOrchestrator(factory_config, github=gh, gateway=ScriptedGateway(handler))
    summary = orch.run_issue(issue.number)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert local_resolver_calls == 0
    assert len(frontier_prompts) == 1
    assert "DO NOT implement unrelated Merge Gate rework tasks" in frontier_prompts[0]
    assert "4 file(s)" in frontier_prompts[0]
    # Control returned to local Plan + Build!
    assert len(plan_prompts) == 1
    assert "<<<<<<<" not in plan_prompts[0]
    assert local_build_calls == 1
    # Verify audit recorded the Frontier conflict resolution event with purpose="conflict_resolve".
    import json

    events = orch.audit.get_role_events(summary.run_id)
    fb_events = [ev for ev in events if ev["role"] == RoleName.FALLBACK_UNBLOCK.value]
    assert len(fb_events) == 1
    assert fb_events[0]["tier"] == "frontier"
    transcript_path = Path(str(fb_events[0].get("transcript_path") or ""))
    assert transcript_path.is_file()
    artifact = json.loads(transcript_path.read_text(encoding="utf-8"))
    payload = artifact.get("structured_output", {})
    assert payload.get("purpose") == "conflict_resolve"
    assert payload.get("conflict_tier") == 2


def test_tier1_exhaustion_escalates_to_tier2_scoped_frontier_then_local_build(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    _, seed = disposable_repo
    factory_config.router.enabled = True
    factory_config.router.frontier_plan_enabled = False
    factory_config.router.local_auto_merge_enabled = False
    factory_config.router.conflict_local_max_files = 3
    factory_config.router.conflict_local_max_hunks = 20
    factory_config.router.conflict_local_max_retries = 2
    factory_config.router.conflict_frontier_assist_enabled = True

    frontier_called = 0

    def _scoped_frontier_resolve(wt: Path, prompt: str) -> None:
        nonlocal frontier_called
        frontier_called += 1
        (wt / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\ndef fn_0_0() -> int:\n    return 300\n",
            encoding="utf-8",
        )

    factory_config.fallback.enabled = True
    factory_config.fallback.provider = "mock"
    factory_config.fallback.providers["mock"] = {"callback": _scoped_frontier_resolve}

    gh, issue = _seed_conflicting_pr_rework(factory_config, seed, num_files=1, hunks_per_file=1)

    local_t1_attempts = 0
    local_build_calls = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal local_t1_attempts, local_build_calls
        if role == RoleName.PLAN:
            return _ok_plan(["calculator.py"])
        if role == RoleName.BUILD:
            prompt = str(messages[1].get("content", "")) if len(messages) > 1 else ""
            if "Merge Conflict Resolution" in prompt:
                if len(messages) == 2:
                    local_t1_attempts += 1
                # Local model fails to remove conflict markers.
                return json_response(
                    {"summary": "Could not resolve", "files_changed": [], "conflicts_resolved": False}
                )
            if len(messages) == 2:
                local_build_calls += 1
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="local_build_after_t2",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                                    "def fn_0_0() -> int:\n    return 300\n\n"
                                    "def rework_marker() -> str:\n    return 'reworked'\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response({"summary": "rework done", "files_changed": ["calculator.py"]})
        if role == RoleName.TEST:
            return _ok_qa()
        if role == RoleName.CODE_REVIEW:
            return _ok_review()
        return _ok_accept()

    orch = FactoryOrchestrator(factory_config, github=gh, gateway=ScriptedGateway(handler))
    summary = orch.run_issue(issue.number)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert local_t1_attempts >= 1
    assert local_t1_attempts <= 2
    assert frontier_called == 1
    assert local_build_calls == 1


def test_tier2_fails_closed_when_markers_remain_or_protected_path_violated(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    _, seed = disposable_repo
    factory_config.router.enabled = True
    factory_config.router.frontier_plan_enabled = False
    factory_config.router.conflict_local_max_files = 0  # Force straight to Tier 2
    factory_config.router.conflict_frontier_assist_enabled = True
    factory_config.self_heal.enabled = False
    factory_config.fallback.enabled = True
    factory_config.fallback.provider = "mock"

    # Case A: Frontier leaves conflict markers behind -> fail closed to NEEDS_HUMAN!
    factory_config.fallback.providers["mock"] = {"callback": lambda wt, prompt: None}
    gh_a, issue_a = _seed_conflicting_pr_rework(
        factory_config, seed, num_files=1, hunks_per_file=1, branch_slug="case-a-markers"
    )
    orch_a = FactoryOrchestrator(
        factory_config,
        github=gh_a,
        gateway=ScriptedGateway(lambda r, m, i: _ok_plan()),
    )
    res_a = orch_a.run_issue(issue_a.number)
    assert res_a.final_status == StatusLabel.NEEDS_HUMAN
    assert "unresolved merge conflict markers" in res_a.reason.lower()

    # Case B: Frontier resolves conflict markers BUT illegally modifies a protected/frozen path!
    push_main_commit(
        seed,
        {
            ".vibefab.yml": (
                "stack: python\n"
                "commands:\n"
                "  test: pytest -q\n"
                "protected_paths:\n"
                "  - '.github/workflows/**'\n"
            ),
            ".github/workflows/ci.yml": "name: CI\n",
        },
        message="chore: add protected workflow",
    )

    def _violating_frontier(wt: Path, prompt: str) -> None:
        (wt / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\ndef fn_0_0() -> int:\n    return 300\n",
            encoding="utf-8",
        )
        (wt / ".github" / "workflows" / "ci.yml").write_text("name: Hacked\n", encoding="utf-8")

    factory_config.fallback.providers["mock"] = {"callback": _violating_frontier}
    gh_b, issue_b = _seed_conflicting_pr_rework(
        factory_config, seed, num_files=1, hunks_per_file=1, branch_slug="case-b-protected"
    )
    orch_b = FactoryOrchestrator(
        factory_config,
        github=gh_b,
        gateway=ScriptedGateway(lambda r, m, i: _ok_plan()),
    )
    res_b = orch_b.run_issue(issue_b.number)
    assert res_b.final_status == StatusLabel.NEEDS_HUMAN
    assert "protected/frozen path" in res_b.reason.lower()
    assert ".github/workflows/ci.yml" in res_b.reason


# ---------------------------------------------------------------------------
# 4. Router: evaluate_plan_route() heavy conflict override
# ---------------------------------------------------------------------------


def test_evaluate_plan_route_overrides_merge_rework_shortcut_on_heavy_conflicts() -> None:
    cfg = FactoryConfig(target_repo="sandbox/router-conflicts")
    cfg.router.enabled = True
    cfg.router.frontier_plan_enabled = True
    cfg.router.frontier_plan_on_merge_rework = False
    cfg.router.conflict_local_max_files = 3
    cfg.router.conflict_local_max_hunks = 20
    target_cfg = TargetRepoConfig(
        stack="python",
        refinement=TargetRepoRefinementConfig(frozen_boundaries=[]),
    )
    issue = GitHubIssue(number=42, title="Fix parser bug", body="Small fix in parser.py")
    meta = ParsedIssueMetadata()

    # 1. No conflicts on merge-gate rework -> keeps local_plan shortcut!
    clean_dec = evaluate_plan_route(
        config=cfg,
        target_config=target_cfg,
        issue=issue,
        metadata=meta,
        is_rework=True,
        prior_merge_rejections=1,
        conflict_info=None,
    )
    assert clean_dec.route == "local_plan"

    # 2. Light conflicts (2 files, 5 hunks <= 3 files / 20 hunks) -> still local_plan shortcut!
    light_ci = MergeConflictInfo(
        conflicting_files=[
            MergeConflictFile(path="a.py", hunk_count=2, conflict_lines=10),
            MergeConflictFile(path="b.py", hunk_count=3, conflict_lines=15),
        ]
    )
    assert is_heavy_merge_conflict(light_ci, cfg.router) is False
    light_dec = evaluate_plan_route(
        config=cfg,
        target_config=target_cfg,
        issue=issue,
        metadata=meta,
        is_rework=True,
        prior_merge_rejections=1,
        conflict_info=light_ci,
    )
    assert light_dec.route == "local_plan"

    # 3. Heavy conflicts by hunk count (2 files, 134 hunks > 20) -> overrides shortcut to frontier_plan!
    heavy_hunks_ci = MergeConflictInfo(
        conflicting_files=[
            MergeConflictFile(path="a.py", hunk_count=80, conflict_lines=400),
            MergeConflictFile(path="b.py", hunk_count=54, conflict_lines=270),
        ]
    )
    assert is_heavy_merge_conflict(heavy_hunks_ci, cfg.router) is True
    heavy_hunks_dec = evaluate_plan_route(
        config=cfg,
        target_config=target_cfg,
        issue=issue,
        metadata=meta,
        is_rework=True,
        prior_merge_rejections=2,
        conflict_info=heavy_hunks_ci,
    )
    assert heavy_hunks_dec.route == "frontier_plan"
    joined_reasons = " ".join(heavy_hunks_dec.reasons)
    assert "2 file(s)" in joined_reasons
    assert "134 hunk(s)" in joined_reasons

    # 4. Heavy conflicts by file count (4 files > 3, even with 4 hunks) -> overrides shortcut to frontier_plan!
    heavy_files_ci = MergeConflictInfo(
        conflicting_files=[
            MergeConflictFile(path=f"f{i}.py", hunk_count=1, conflict_lines=5)
            for i in range(4)
        ]
    )
    assert is_heavy_merge_conflict(heavy_files_ci, cfg.router) is True
    heavy_files_dec = evaluate_plan_route(
        config=cfg,
        target_config=target_cfg,
        issue=issue,
        metadata=meta,
        is_rework=True,
        prior_merge_rejections=1,
        conflict_info=heavy_files_ci,
    )
    assert heavy_files_dec.route == "frontier_plan"
    assert "4 file(s)" in " ".join(heavy_files_dec.reasons)


# ---------------------------------------------------------------------------
# 5. Zero-Progress Retry Plateau Guard (unit + end-to-end)
# ---------------------------------------------------------------------------


def test_retry_ratchet_plateau_counting_improvement_reset_and_regression_rollback(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    (repo / "a.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    runner = GitWorktreeRunner(clone_url=str(repo), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(issue_number=7, worktree_path=repo, branch_name="b", base_branch="main")
    cfg = FactoryConfig(target_repo="sandbox/plateau")
    cfg.guardrails.push_checkpoints_to_remote = False
    cfg.guardrails.max_plateau_retries_per_step = 3
    events: list[dict[str, Any]] = []

    ctx = PipelineContext(
        config=cfg,
        target_config=TargetRepoConfig(stack="python"),
        github=InMemoryGitHubControlPlane("sandbox/plateau"),
        workspace=runner,
        handle=handle,
        gateway=ScriptedGateway(lambda r, m, i: _ok_plan()),
        audit=None,  # type: ignore[arg-type]
        issue=GitHubIssue(number=7, title="Plateau unit test"),
        metadata=ParsedIssueMetadata(),
        existing_pr=None,
        budget=CostBudgetTracker(cfg.guardrails),
        on_event=events.append,
    )

    def _dev_out(stdout: str, failures: list[str] | None = None) -> DeveloperOutput:
        return DeveloperOutput(
            summary="retry attempt",
            local_checks_passed=False,
            command_evidence=[
                CommandEvidence(name="test", command="pytest -q", exit_code=1, stdout=stdout)
            ],
            failures=failures or ["test failed"],
        )

    state: FactoryGraphState = {"run_id": "run-1", **_clear_retry_ratchet_state()}

    # 1. Baseline failure: 19 passed, 9 failed -> plateau=0
    (repo / "a.py").write_text("X = 2\n", encoding="utf-8")
    _, upd1 = _apply_retry_regression_ratchet(
        ctx, state, step_key="step-1", output=_dev_out("19 passed, 9 failed"), new_feedback="fb1"
    )
    state.update(upd1)
    assert state["consecutive_plateau_retries"] == 0
    assert state["best_retry_label"] == "19 passed, 9 failed"

    # 2. Same score -> plateau=1
    (repo / "a.py").write_text("X = 3\n", encoding="utf-8")
    _, upd2 = _apply_retry_regression_ratchet(
        ctx, state, step_key="step-1", output=_dev_out("19 passed, 9 failed"), new_feedback="fb2"
    )
    state.update(upd2)
    assert state["consecutive_plateau_retries"] == 1
    assert any(e.get("type") == "retry_plateau" for e in events)

    # 3. Regression -> rolls back to X = 3 and preserves plateau=1
    (repo / "a.py").write_text("SYNTAX BROKEN\n", encoding="utf-8")
    fb_reg, upd3 = _apply_retry_regression_ratchet(
        ctx, state, step_key="step-1", output=_dev_out("10 passed, 18 failed"), new_feedback="fb3"
    )
    state.update(upd3)
    assert "[Regression Reverted]" in fb_reg
    assert (repo / "a.py").read_text(encoding="utf-8") == "X = 3\n"
    assert state["consecutive_plateau_retries"] == 1

    # 4. Strict improvement (22 passed, 6 failed) -> resets plateau=0!
    (repo / "a.py").write_text("X = 4\n", encoding="utf-8")
    _, upd4 = _apply_retry_regression_ratchet(
        ctx, state, step_key="step-1", output=_dev_out("22 passed, 6 failed"), new_feedback="fb4"
    )
    state.update(upd4)
    assert state["consecutive_plateau_retries"] == 0
    assert state["best_retry_label"] == "22 passed, 6 failed"

    # 5. Plateau twice on step-1, then switch to step-2 -> resets plateau=0!
    _, upd5 = _apply_retry_regression_ratchet(
        ctx, state, step_key="step-1", output=_dev_out("22 passed, 6 failed"), new_feedback="fb5"
    )
    state.update(upd5)
    assert state["consecutive_plateau_retries"] == 1
    _, upd6 = _apply_retry_regression_ratchet(
        ctx, state, step_key="step-2", output=_dev_out("22 passed, 6 failed"), new_feedback="fb6"
    )
    state.update(upd6)
    assert state["consecutive_plateau_retries"] == 0


def test_plateau_guard_short_circuits_local_retries_into_fallback_unblock(
    factory_config: FactoryConfig,
) -> None:
    """With max_build_retries_per_step=8 and max_plateau_retries_per_step=3, a local build
    stuck at the exact same test score (1 passed, 1 failed) across changing diffs short-circuits
    after 3 plateau retries (4 total local attempts, NOT 8!) directly into fallback_unblock."""
    factory_config.router.enabled = True
    factory_config.router.frontier_plan_enabled = False
    factory_config.router.local_auto_merge_enabled = False
    factory_config.guardrails.max_build_retries_per_step = 8
    factory_config.guardrails.max_plateau_retries_per_step = 3
    factory_config.guardrails.max_stagnant_cycles = 10
    factory_config.fallback.enabled = True
    factory_config.fallback.trigger_after_build_retries = 0  # Only stall/plateau can trigger fallback
    factory_config.fallback.provider = "mock"

    fallback_reasons: list[str] = []

    def _fallback_fix(wt: Path, prompt: str) -> None:
        fallback_reasons.append(prompt)
        (wt / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def subtract(a: int, b: int) -> int:\n    return a - b\n",
            encoding="utf-8",
        )

    factory_config.fallback.providers["mock"] = {
        "callback": _fallback_fix,
        "summary": "Fixed subtract() bug after local plateau.",
    }

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add subtract (plateau test)",
        body="Implement subtract(a, b).",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    local_build_attempts = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal local_build_attempts
        if role == RoleName.SPEC:
            return json_response(
                {"decision": "proceed", "summary": "Add subtract", "acceptance_criteria": ["subtract"]}
            )
        if role == RoleName.PLAN:
            return _ok_plan(["calculator.py", "test_sub.py"])
        if role == RoleName.BUILD:
            if len(messages) == 2:
                local_build_attempts += 1
                # Every retry writes a slightly different wrong implementation (so diff_fp & fail_fp
                # change every time!), yet keeps the exact same score: 1 passed, 1 failed.
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"p_a_{local_build_attempts}",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    f"# attempt {local_build_attempts}\n"
                                    "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                                    f"def subtract(a: int, b: int) -> int:\n    return a + b + {local_build_attempts}\n"
                                ),
                            },
                        ),
                        ToolCallRequest(
                            id=f"p_b_{local_build_attempts}",
                            name="write_file",
                            arguments={
                                "path": "test_sub.py",
                                "content": (
                                    "from calculator import add, subtract\n\n"
                                    "def test_add_ok() -> None:\n    assert add(2, 3) == 5\n\n"
                                    "def test_sub_fail() -> None:\n    assert subtract(5, 2) == 3\n"
                                ),
                            },
                        ),
                    ]
                )
            return json_response({"summary": f"attempt {local_build_attempts}", "files_changed": ["calculator.py"]})
        if role == RoleName.TEST:
            return _ok_qa()
        if role == RoleName.CODE_REVIEW:
            return _ok_review()
        return _ok_accept()

    orch = FactoryOrchestrator(factory_config, github=gh, gateway=ScriptedGateway(handler))
    summary = orch.run_issue(issue.number)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    # 1 baseline + 3 plateau retries = 4 total local attempts (stopped well before max_build_retries=8!)
    assert local_build_attempts == 4
    assert len(fallback_reasons) == 1
    assert "Local build plateaued at '2 passed, 1 failed' for 3 consecutive retries" in fallback_reasons[0]
