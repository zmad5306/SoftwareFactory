"""Integration tests for GitWorktreeRunner including real merge conflict capture & resolution."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import push_main_commit

from software_factory.safety import SafetyViolationError
from software_factory.workspace.git_worktree import GitWorktreeRunner


def test_git_worktree_lifecycle_and_autonomous_conflict_capture(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, seed = disposable_repo
    runner = GitWorktreeRunner(
        clone_url=str(origin),
        workspaces_dir=tmp_path / "workspaces",
        repo_slug="sandbox/calculator",
    )

    # 1. Initial feature branch creation, edit, commit, and push.
    handle = runner.prepare_issue_workspace(
        issue_number=1,
        branch_name="factory/issue-1-multiply",
        base_branch="main",
        is_rework=False,
    )
    assert handle.conflict_info is None
    (handle.worktree_path / "calculator.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n\n\n"
        "def multiply(a: int, b: int) -> int:\n"
        "    return a * b\n",
        encoding="utf-8",
    )
    assert runner.commit_all(handle, "feat: add multiply") is True
    runner.push_branch(handle)
    runner.cleanup_workspace(handle)

    # 2. Land a conflicting edit on main touching the same area of calculator.py.
    push_main_commit(
        seed,
        {
            "calculator.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n\n\n"
                "def subtract(a: int, b: int) -> int:\n"
                "    return a - b\n"
            )
        },
        message="feat: add subtract on main",
    )

    # 3. Prepare rework workspace -> must run git merge origin/main and capture conflicts!
    rework_handle = runner.prepare_issue_workspace(
        issue_number=1,
        branch_name="factory/issue-1-multiply",
        base_branch="main",
        is_rework=True,
    )
    assert rework_handle.conflict_info is not None
    assert rework_handle.conflict_info.has_conflicts
    assert [f.path for f in rework_handle.conflict_info.conflicting_files] == ["calculator.py"]
    assert "<<<<<<<" in rework_handle.conflict_info.conflicting_files[0].content_snippet

    # Cannot commit while conflict markers remain.
    assert runner.find_unresolved_conflicts(rework_handle) == ["calculator.py"]
    with pytest.raises(RuntimeError, match="conflict markers remain"):
        runner.commit_all(rework_handle, "broken merge")

    # 4. Resolve conflict cleanly preserving both main (subtract) and branch (multiply).
    (rework_handle.worktree_path / "calculator.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n\n\n"
        "def subtract(a: int, b: int) -> int:\n"
        "    return a - b\n\n\n"
        "def multiply(a: int, b: int) -> int:\n"
        "    return a * b\n",
        encoding="utf-8",
    )
    assert runner.find_unresolved_conflicts(rework_handle) == []
    assert runner.commit_all(rework_handle, "fix: resolve merge conflict with main") is True
    runner.push_branch(rework_handle)
    runner.cleanup_workspace(rework_handle)


def test_git_worktree_refuses_push_to_main(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, _ = disposable_repo
    runner = GitWorktreeRunner(
        clone_url=str(origin),
        workspaces_dir=tmp_path / "workspaces",
        repo_slug="sandbox/calculator",
    )
    handle = runner.prepare_issue_workspace(
        issue_number=99,
        branch_name="factory/issue-99-safe",
        base_branch="main",
    )
    handle.branch_name = "main"
    with pytest.raises(SafetyViolationError, match="protected branch"):
        runner.push_branch(handle)
    runner.cleanup_workspace(handle)
