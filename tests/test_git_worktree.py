"""Integration tests for GitWorktreeRunner including real merge conflict capture & resolution."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from conftest import push_main_commit

from vibefab.safety import SafetyViolationError
from vibefab.workspace.git_worktree import (
    GitWorktreeRunner,
    prune_orphaned_worktrees,
)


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


def test_cleanup_workspace_removes_readonly_artifacts_and_deletes_local_branch(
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
        issue_number=10,
        branch_name="factory/issue-10-readonly",
        base_branch="main",
    )
    # Simulate a read-only build artifact (e.g. Go mod cache / Rust target file).
    ro_dir = handle.worktree_path / "target" / "readonly_cache"
    ro_dir.mkdir(parents=True)
    ro_file = ro_dir / "artifact.bin"
    ro_file.write_bytes(b"x" * 4096)
    os.chmod(ro_file, stat.S_IRUSR)
    os.chmod(ro_dir, stat.S_IRUSR | stat.S_IXUSR)

    assert runner._branch_exists("refs/heads/factory/issue-10-readonly")
    runner.cleanup_workspace(handle)

    assert not handle.worktree_path.exists()
    assert not runner._branch_exists("refs/heads/factory/issue-10-readonly")
    assert runner._branch_exists("refs/heads/main")


def test_prune_orphaned_worktrees_reclaims_crashed_worktrees_and_respects_keep_paths(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, _ = disposable_repo
    workspaces_dir = tmp_path / "workspaces"
    runner = GitWorktreeRunner(
        clone_url=str(origin),
        workspaces_dir=workspaces_dir,
        repo_slug="sandbox/calculator",
    )
    wt10 = runner.prepare_issue_workspace(
        issue_number=10,
        branch_name="factory/issue-10-crashed",
        base_branch="main",
    )
    (wt10.worktree_path / "target.bin").write_bytes(b"a" * 8192)

    wt11 = runner.prepare_issue_workspace(
        issue_number=11,
        branch_name="factory/issue-11-active",
        base_branch="main",
    )
    uat_orphan = runner.worktrees_dir / "uat-issue-10"
    uat_orphan.mkdir(parents=True)
    (uat_orphan / "blob.bin").write_bytes(b"b" * 4096)

    # Keep wt11 active; sweep wt10 + uat-issue-10 + stale factory/issue-10-crashed branch.
    res = prune_orphaned_worktrees(workspaces_dir, keep_paths=[wt11.worktree_path])
    assert not wt10.worktree_path.exists()
    assert not uat_orphan.exists()
    assert wt11.worktree_path.exists()
    assert len(res.removed_worktrees) == 2
    assert res.reclaimed_bytes >= 12288
    assert "factory/issue-10-crashed" in res.deleted_branches
    assert not runner._branch_exists("refs/heads/factory/issue-10-crashed")
    # Active worktree branch & main remain intact.
    assert runner._branch_exists("refs/heads/factory/issue-11-active")
    assert runner._branch_exists("refs/heads/main")

    # Full sweep with no exclusions cleans up wt11 as well.
    res2 = prune_orphaned_worktrees(workspaces_dir)
    assert not wt11.worktree_path.exists()
    assert len(res2.removed_worktrees) == 1
    assert not runner._branch_exists("refs/heads/factory/issue-11-active")


def test_cleanup_workspace_preserves_local_branch_when_requested(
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
        issue_number=12,
        branch_name="factory/issue-12-wip",
        base_branch="main",
    )
    (handle.worktree_path / "wip_feature.py").write_text("VALUE = 42\n", encoding="utf-8")
    assert runner.commit_all(handle, "wip: checkpoint before escalation (#12)")
    handle.preserve_branch = True

    runner.cleanup_workspace(handle)

    # Worktree directory is removed to reclaim disk space, while the local WIP branch survives.
    assert not handle.worktree_path.exists()
    assert runner._branch_exists("refs/heads/factory/issue-12-wip")

    # A subsequent rework run picks up the preserved local WIP branch cleanly.
    resumed = runner.prepare_issue_workspace(
        issue_number=12,
        branch_name="factory/issue-12-wip",
        base_branch="main",
        is_rework=True,
    )
    assert (resumed.worktree_path / "wip_feature.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    runner.cleanup_workspace(resumed)
    assert not runner._branch_exists("refs/heads/factory/issue-12-wip")


def test_prune_orphaned_worktrees_preserves_wip_checkpoint_branches_by_default(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, _ = disposable_repo
    workspaces_dir = tmp_path / "workspaces"
    runner = GitWorktreeRunner(
        clone_url=str(origin),
        workspaces_dir=workspaces_dir,
        repo_slug="sandbox/calculator",
    )

    # Create a preserved escalation WIP branch (as node_mark_needs_human does) and remove its worktree.
    wip_handle = runner.prepare_issue_workspace(
        issue_number=10,
        branch_name="factory/issue-10-wip-checkpoint",
        base_branch="main",
    )
    (wip_handle.worktree_path / "wip.py").write_text("WIP = True\n", encoding="utf-8")
    assert runner.commit_all(wip_handle, "wip: checkpoint before escalation (#10)")
    wip_handle.preserve_branch = True
    runner.cleanup_workspace(wip_handle)

    # Also create a normal orphaned branch/worktree (without WIP checkpoint commit).
    stale_handle = runner.prepare_issue_workspace(
        issue_number=11,
        branch_name="factory/issue-11-stale",
        base_branch="main",
    )
    (stale_handle.worktree_path / "junk.bin").write_bytes(b"z" * 2048)

    # Default GC (startup / daemon / `factory cleanup`): removes stale worktree & stale branch,
    # while keeping the escalation WIP checkpoint branch intact.
    res = prune_orphaned_worktrees(workspaces_dir)
    assert not stale_handle.worktree_path.exists()
    assert "factory/issue-11-stale" in res.deleted_branches
    assert not runner._branch_exists("refs/heads/factory/issue-11-stale")
    assert "factory/issue-10-wip-checkpoint" in res.preserved_wip_branches
    assert runner._branch_exists("refs/heads/factory/issue-10-wip-checkpoint")

    # Resuming via rework still gets the preserved WIP file after a restart/GC sweep.
    resumed = runner.prepare_issue_workspace(
        issue_number=10,
        branch_name="factory/issue-10-wip-checkpoint",
        base_branch="main",
        is_rework=True,
    )
    assert (resumed.worktree_path / "wip.py").read_text(encoding="utf-8") == "WIP = True\n"
    resumed.preserve_branch = True
    runner.cleanup_workspace(resumed)

    # Explicit opt-in (`keep_wip_branches=False` / `--include-wip`) deletes WIP branches too.
    res_all = prune_orphaned_worktrees(workspaces_dir, keep_wip_branches=False)
    assert "factory/issue-10-wip-checkpoint" in res_all.deleted_branches
    assert not runner._branch_exists("refs/heads/factory/issue-10-wip-checkpoint")


def test_prune_orphaned_worktrees_preserves_multi_step_build_checkpoints(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    """Service restart GC must preserve `wip(step-...)` + `VibeFab-Build-Step:` branches so multi-step builds resume."""
    origin, _ = disposable_repo
    workspaces_dir = tmp_path / "workspaces"
    runner = GitWorktreeRunner(
        clone_url=str(origin),
        workspaces_dir=workspaces_dir,
        repo_slug="sandbox/calculator",
    )

    step_handle = runner.prepare_issue_workspace(
        issue_number=47,
        branch_name="vibefab/issue-47-multi-step",
        base_branch="main",
    )
    (step_handle.worktree_path / "step1.py").write_text("STEP1 = True\n", encoding="utf-8")
    assert runner.commit_all(
        step_handle,
        "wip(step-1/3): Scaffold crate\n\nVibeFab-Build-Step: step-1",
    )

    # Simulate an abrupt service restart: startup GC removes the worktree dir,
    # but MUST keep the branch with its step-1 checkpoint intact.
    res = prune_orphaned_worktrees(workspaces_dir)
    assert not step_handle.worktree_path.exists()
    assert "vibefab/issue-47-multi-step" in res.preserved_wip_branches
    assert runner._branch_exists("refs/heads/vibefab/issue-47-multi-step")

    # Next fresh run (even with is_rework=False) resumes with step1.py intact!
    resumed = runner.prepare_issue_workspace(
        issue_number=47,
        branch_name="vibefab/issue-47-multi-step",
        base_branch="main",
        is_rework=False,
    )
    assert (resumed.worktree_path / "step1.py").read_text(encoding="utf-8") == "STEP1 = True\n"

    # Now also commit an escalation `wip: checkpoint` snapshot and advance origin/main with a
    # non-conflicting config change (like enabling `.vibefab.yml` sidecars).
    (resumed.worktree_path / "step2.py").write_text("STEP2 = True\n", encoding="utf-8")
    assert runner.commit_all(resumed, "wip: checkpoint before escalation (#47)")
    resumed.preserve_branch = True
    runner.cleanup_workspace(resumed)

    # Advance origin/main with an unrelated file
    _, seed_repo = disposable_repo
    (seed_repo / "config.yml").write_text("services: [postgres]\n", encoding="utf-8")
    runner._run_git(["add", "config.yml"], cwd=seed_repo)
    runner._run_git(["commit", "-m", "chore: enable postgres"], cwd=seed_repo)
    runner._run_git(["push", "origin", "main"], cwd=seed_repo)

    # Re-preparing the workspace preserves BOTH step1/step2 WIP files AND merges origin/main cleanly!
    resumed2 = runner.prepare_issue_workspace(
        issue_number=47,
        branch_name="vibefab/issue-47-multi-step",
        base_branch="main",
        is_rework=False,
    )
    assert (resumed2.worktree_path / "step1.py").read_text(encoding="utf-8") == "STEP1 = True\n"
    assert (resumed2.worktree_path / "step2.py").read_text(encoding="utf-8") == "STEP2 = True\n"
    assert (resumed2.worktree_path / "config.yml").read_text(encoding="utf-8") == "services: [postgres]\n"
    runner.cleanup_workspace(resumed2)


def test_commit_all_and_diff_skip_ephemeral_build_artifacts_without_gitignore(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, _ = disposable_repo
    runner = GitWorktreeRunner(
        clone_url=str(origin),
        workspaces_dir=tmp_path / "workspaces",
        repo_slug="sandbox/rust-greenfield",
    )
    handle = runner.prepare_issue_workspace(
        issue_number=36,
        branch_name="vibefab/issue-36-rust-bootstrap",
        base_branch="main",
    )

    # Simulate a greenfield Rust workspace without `.gitignore` producing Cargo `target/` + caches.
    (handle.worktree_path / "Cargo.toml").write_text('[workspace]\nmembers = []\n', encoding="utf-8")
    (handle.worktree_path / "src").mkdir(exist_ok=True)
    (handle.worktree_path / "src" / "lib.rs").write_text("pub fn ok() -> bool { true }\n", encoding="utf-8")
    (handle.worktree_path / "target" / "debug").mkdir(parents=True)
    (handle.worktree_path / "target" / ".rustc_info.json").write_text("{}", encoding="utf-8")
    (handle.worktree_path / "target" / "debug" / "libdemo.rlib").write_bytes(b"\x00\x01binary")
    (handle.worktree_path / "ui" / "node_modules" / "pkg").mkdir(parents=True)
    (handle.worktree_path / "ui" / "node_modules" / "pkg" / "index.js").write_text("module.exports={}", encoding="utf-8")

    # Diff and changed-files omit ephemeral artifacts before commit.
    changed_before = runner.get_changed_files(handle)
    assert "Cargo.toml" in changed_before
    assert "src/lib.rs" in changed_before
    assert not any(p.startswith("target/") or "node_modules/" in p for p in changed_before)
    diff_before = runner.get_diff(handle, against_base=True)
    assert "target/.rustc_info.json" not in diff_before
    assert "node_modules/" not in diff_before

    # commit_all commits real source files and refuses to stage newly-added target/ or node_modules/.
    assert runner.commit_all(handle, "feat: bootstrap rust workspace (#36)")
    tracked = runner._run_git(
        ["ls-files"], cwd=handle.worktree_path, check=True
    ).stdout.splitlines()
    assert "Cargo.toml" in tracked
    assert "src/lib.rs" in tracked
    assert not any(p.startswith("target/") or "node_modules/" in p for p in tracked)
    runner.cleanup_workspace(handle)

