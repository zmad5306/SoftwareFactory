"""Local git worktree workspace runner with autonomous merge conflict capture."""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from vibefab.coordination import default_coordinator
from vibefab.models import CommandEvidence, MergeConflictFile, MergeConflictInfo
from vibefab.safety import SafetyViolationError, validate_shell_command
from vibefab.workspace.base import WIP_CHECKPOINT_COMMIT_PREFIX, WorkspaceHandle

logger = logging.getLogger(__name__)

_CONFLICT_MARKER_RE = re.compile(r"^(?:<{7}\s|\|{7}\s|={7}$|>{7}\s)", re.MULTILINE)

MECHANICAL_LOCKFILE_NAMES: frozenset[str] = frozenset(
    {
        "Cargo.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
        "poetry.lock",
    }
)


def count_conflict_hunks_and_lines(text: str) -> tuple[int, int]:
    """Count conflict marker hunks and total lines spanned by conflict blocks in full file text."""
    hunk_count = 0
    conflict_lines = 0
    in_conflict = False
    for line in text.splitlines():
        if line.startswith("<<<<<<<"):
            if not in_conflict:
                hunk_count += 1
                in_conflict = True
            conflict_lines += 1
        elif in_conflict:
            conflict_lines += 1
            if line.startswith(">>>>>>>"):
                in_conflict = False
    return hunk_count, conflict_lines


@dataclass
class WorktreeCleanupResult:
    """Summary of reclaimed worktrees, local branches, and disk space."""

    removed_worktrees: list[str] = field(default_factory=list)
    deleted_branches: list[str] = field(default_factory=list)
    preserved_wip_branches: list[str] = field(default_factory=list)
    reclaimed_bytes: int = 0

    @property
    def reclaimed_mb(self) -> float:
        return round(self.reclaimed_bytes / (1024 * 1024), 2)


def _dir_size_bytes(path: Path) -> int:
    """Best-effort recursive size calculation in bytes (ignoring symlinks and vanished files)."""
    if not path.exists():
        return 0
    if path.is_file() or path.is_symlink():
        try:
            return path.lstat().st_size
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for fname in files:
            fpath = os.path.join(root, fname)
            try:
                total += os.lstat(fpath).st_size
            except OSError:
                continue
    return total


def _handle_rmtree_error(func: Callable[..., object], path: str, exc: BaseException) -> None:
    """Make read-only build artifacts (e.g. Go mod cache / Rust target) writable and retry."""
    if isinstance(exc, PermissionError):
        try:
            parent = os.path.dirname(path)
            if parent and os.path.exists(parent):
                os.chmod(parent, os.stat(parent).st_mode | stat.S_IWUSR | stat.S_IXUSR)
            os.chmod(path, os.stat(path).st_mode | stat.S_IWUSR | stat.S_IRUSR)
            func(path)
            return
        except OSError:
            pass
    raise exc


def _force_rmtree(path: Path) -> None:
    """Reliably remove a directory tree even when it contains read-only files."""
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return
    shutil.rmtree(path, onexc=_handle_rmtree_error)

_REDACTED_ENV_KEYS = frozenset(
    {
        "LOCAL_AI_API_KEY",
        "LLM_API_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_APP_PRIVATE_KEY",
        "GITHUB_APP_PRIVATE_KEY_PATH",
        "GITHUB_WEBHOOK_SECRET",
        "OPENAI_API_KEY",
    }
)


def _standard_toolchain_dirs(home: Path | None = None) -> list[Path]:
    """Return common user and system toolchain bin directories (Rust, Go, Python, Node, Homebrew)."""
    user_home = home or Path.home()
    candidates: list[Path] = [
        user_home / ".cargo" / "bin",
        user_home / "go" / "bin",
        Path("/usr/local/go/bin"),
        user_home / ".local" / "bin",
        user_home / ".bun" / "bin",
        user_home / ".deno" / "bin",
        user_home / ".volta" / "bin",
        user_home / ".pyenv" / "shims",
        user_home / ".asdf" / "shims",
        user_home / ".mise" / "shims",
        Path("/opt/homebrew/bin"),
        Path("/opt/homebrew/sbin"),
        Path("/usr/local/bin"),
    ]
    nvm_node_dir = user_home / ".nvm" / "versions" / "node"
    if nvm_node_dir.is_dir():
        nvm_bins = sorted(
            (p / "bin" for p in nvm_node_dir.iterdir() if (p / "bin").is_dir()),
            key=lambda p: p.parent.name,
            reverse=True,
        )
        if nvm_bins:
            candidates.append(nvm_bins[0])
    return candidates


def build_command_env(
    base_env: Mapping[str, str] | None = None,
    *,
    home: Path | None = None,
) -> dict[str, str]:
    """Build a sanitized command environment with standard user toolchain directories on PATH."""
    source_env = os.environ if base_env is None else base_env
    cmd_env = {k: v for k, v in source_env.items() if k not in _REDACTED_ENV_KEYS}
    cmd_env["PYTHONDONTWRITEBYTECODE"] = "1"

    raw_path = cmd_env.get("PATH", "")
    existing_entries = [entry for entry in raw_path.split(os.pathsep) if entry]
    seen_entries = set(existing_entries)
    for candidate in _standard_toolchain_dirs(home=home):
        candidate_str = str(candidate)
        if candidate_str not in seen_entries and candidate.is_dir():
            existing_entries.append(candidate_str)
            seen_entries.add(candidate_str)

    if existing_entries:
        cmd_env["PATH"] = os.pathsep.join(existing_entries)
    return cmd_env


_EPHEMERAL_BUILD_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)


def _is_ephemeral_build_artifact(rel_path: str, worktree_root: Path) -> bool:
    """Return True if `rel_path` sits inside an ephemeral build/cache directory (e.g. Cargo `target/`)."""
    parts = Path(rel_path.replace("\\", "/")).parts
    dir_parts = parts[:-1]
    if any(part in _EPHEMERAL_BUILD_DIRS for part in dir_parts):
        return True
    # Guard Rust Cargo build output directories (`target/`) even on greenfield repos lacking `.gitignore`.
    return "target" in dir_parts and (
        (worktree_root / "Cargo.toml").is_file()
        or any(
            (worktree_root / "target" / marker).exists()
            for marker in ("debug", "release", ".rustc_info.json", "CACHEDIR.TAG")
        )
    )


class GitWorktreeRunner:
    """Manages a cached clone + per-issue git worktrees with branch sync and conflict capture."""

    def __init__(
        self,
        clone_url: str,
        workspaces_dir: Path,
        repo_slug: str = "target",
        git_author_name: str = "VibeFab",
        git_author_email: str = "vibefab@local",
        git_token_provider: Callable[[], str | None] | None = None,
        git_author_provider: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        self.clone_url = clone_url
        self.workspaces_dir = workspaces_dir.resolve()
        safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", repo_slug)
        self.repo_root = self.workspaces_dir / safe_slug
        self.base_clone_path = self.repo_root / "repo"
        self.worktrees_dir = self.repo_root / "worktrees"
        self.git_author_name = git_author_name
        self.git_author_email = git_author_email
        self._git_token_provider = git_token_provider
        self._git_author_provider = git_author_provider
        self._resolved_author: tuple[str, str] | None = None
        self._git_lock = default_coordinator().git_lock(str(self.base_clone_path))

    def _resolve_git_author(self) -> tuple[str, str]:
        if self._resolved_author is not None:
            return self._resolved_author
        if self._git_author_provider is not None:
            try:
                name, email = self._git_author_provider()
                if name and email:
                    self._resolved_author = (name, email)
                    return self._resolved_author
            except Exception:  # noqa: BLE001
                pass
        return (self.git_author_name, self.git_author_email)

    def _apply_git_http_auth_env(self, env: dict[str, str]) -> None:
        """Inject transient x-access-token HTTP header via GIT_CONFIG_* env vars.

        Never writes credentials to `.git/config` or command-line argv.
        """
        if self._git_token_provider is None:
            return
        parsed = urlsplit(self.clone_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return
        token = self._git_token_provider()
        if not token:
            return

        host = parsed.hostname or parsed.netloc
        host_with_port = f"{host}:{parsed.port}" if parsed.port else host
        origin_prefix = f"{parsed.scheme}://{host_with_port}/"
        basic_b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")

        try:
            count = int(env.get("GIT_CONFIG_COUNT", "0"))
        except ValueError:
            count = 0

        env[f"GIT_CONFIG_KEY_{count}"] = f"http.{origin_prefix}.extraHeader"
        env[f"GIT_CONFIG_VALUE_{count}"] = f"AUTHORIZATION: basic {basic_b64}"
        env[f"GIT_CONFIG_KEY_{count + 1}"] = "credential.helper"
        env[f"GIT_CONFIG_VALUE_{count + 1}"] = ""
        env["GIT_CONFIG_COUNT"] = str(count + 2)

    def _run_git(
        self,
        args: list[str],
        cwd: Path,
        check: bool = True,
        timeout: int = 120,
        use_network_auth: bool = False,
        extra_env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
        git_subcmd = ""
        idx = 0
        while idx < len(args):
            if args[idx] == "-c" and idx + 1 < len(args):
                idx += 2
                continue
            if args[idx].startswith("-"):
                idx += 1
                continue
            git_subcmd = args[idx]
            break
        if git_subcmd in {"commit", "merge", "cherry-pick", "revert"}:
            author_name, author_email = self._resolve_git_author()
        else:
            author_name, author_email = (self.git_author_name, self.git_author_email)
        env["GIT_AUTHOR_NAME"] = author_name
        env["GIT_AUTHOR_EMAIL"] = author_email
        env["GIT_COMMITTER_NAME"] = author_name
        env["GIT_COMMITTER_EMAIL"] = author_email
        if use_network_auth:
            self._apply_git_http_auth_env(env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
            env=env,
        )

    def _ensure_base_clone(self) -> None:
        with self._git_lock:
            self.repo_root.mkdir(parents=True, exist_ok=True)
            self.worktrees_dir.mkdir(parents=True, exist_ok=True)
            if not (self.base_clone_path / ".git").exists():
                self._run_git(
                    ["clone", self.clone_url, str(self.base_clone_path)],
                    cwd=self.repo_root,
                    use_network_auth=True,
                )
            else:
                self._run_git(
                    ["remote", "set-url", "origin", self.clone_url], cwd=self.base_clone_path
                )
                self._run_git(
                    ["fetch", "--all", "--prune"],
                    cwd=self.base_clone_path,
                    use_network_auth=True,
                )

    def _branch_exists(self, ref: str) -> bool:
        proc = self._run_git(
            ["rev-parse", "--verify", "--quiet", ref],
            cwd=self.base_clone_path,
            check=False,
        )
        return proc.returncode == 0

    def _auto_resolve_mechanical_conflicts(self, worktree_path: Path) -> list[str]:
        """Tier-0 deterministic pre-resolution for purely mechanical lockfile conflicts.

        Resolves unmerged lockfiles by checking out `--theirs` and staging them; fails closed
        for any file where git checkout/add fails or conflict markers still remain.
        """
        unmerged_proc = self._run_git(
            ["diff", "--name-only", "--diff-filter=U"],
            cwd=worktree_path,
            check=False,
        )
        unmerged_paths = [p.strip() for p in unmerged_proc.stdout.splitlines() if p.strip()]
        auto_resolved: list[str] = []
        for rel_path in unmerged_paths:
            if Path(rel_path).name not in MECHANICAL_LOCKFILE_NAMES:
                continue
            checkout_proc = self._run_git(
                ["checkout", "--theirs", "--", rel_path],
                cwd=worktree_path,
                check=False,
            )
            if checkout_proc.returncode != 0:
                logger.warning(
                    "Tier-0 lockfile auto-resolve failed checkout --theirs for %s: %s",
                    rel_path,
                    (checkout_proc.stderr or checkout_proc.stdout).strip()[:300],
                )
                continue
            full_path = worktree_path / rel_path
            if full_path.is_file():
                try:
                    content = full_path.read_text(encoding="utf-8", errors="replace")
                    if _CONFLICT_MARKER_RE.search(content):
                        logger.warning(
                            "Tier-0 lockfile auto-resolve left conflict markers in %s; failing closed",
                            rel_path,
                        )
                        continue
                except OSError:
                    continue
            add_proc = self._run_git(
                ["add", "--", rel_path],
                cwd=worktree_path,
                check=False,
            )
            if add_proc.returncode != 0:
                logger.warning(
                    "Tier-0 lockfile auto-resolve failed git add for %s: %s",
                    rel_path,
                    (add_proc.stderr or add_proc.stdout).strip()[:300],
                )
                continue
            auto_resolved.append(rel_path)

        if auto_resolved:
            logger.info(
                "Tier-0 deterministic pre-resolution auto-resolved %d mechanical lockfile(s): %s",
                len(auto_resolved),
                ", ".join(auto_resolved),
            )
        return auto_resolved

    def _capture_conflicts(
        self,
        worktree_path: Path,
        base_branch: str,
        merge_output: str,
        *,
        auto_resolved_files: list[str] | None = None,
    ) -> MergeConflictInfo:
        unmerged_proc = self._run_git(
            ["diff", "--name-only", "--diff-filter=U"],
            cwd=worktree_path,
            check=False,
        )
        paths = [p.strip() for p in unmerged_proc.stdout.splitlines() if p.strip()]
        conflict_files: list[MergeConflictFile] = []
        for rel_path in paths:
            full_path = worktree_path / rel_path
            snippet = ""
            hunk_count = 0
            conflict_lines = 0
            if full_path.is_file():
                try:
                    full_text = full_path.read_text(encoding="utf-8", errors="replace")
                    hunk_count, conflict_lines = count_conflict_hunks_and_lines(full_text)
                    snippet = full_text[:8000]
                except OSError:
                    snippet = "<unreadable binary or missing file>"
            conflict_files.append(
                MergeConflictFile(
                    path=rel_path,
                    content_snippet=snippet,
                    hunk_count=hunk_count,
                    conflict_lines=conflict_lines,
                )
            )

        recent_proc = self._run_git(
            ["log", f"origin/{base_branch}", "--oneline", "-n", "10"],
            cwd=worktree_path,
            check=False,
        )
        return MergeConflictInfo(
            base_branch=base_branch,
            conflicting_files=conflict_files,
            auto_resolved_files=list(auto_resolved_files or []),
            main_recent_commits=recent_proc.stdout.strip(),
            raw_output=merge_output.strip(),
        )

    def _has_resumable_step_checkpoints(
        self,
        branch_ref: str,
        base_ref: str,
        *,
        include_wip_checkpoints: bool = False,
    ) -> bool:
        """Return True if `branch_ref` has 1+ commits ahead of `base_ref`, all with
        `VibeFab-Build-Step:` trailers (or `wip: checkpoint` when `include_wip_checkpoints=True`)."""
        mb_proc = self._run_git(
            ["merge-base", base_ref, branch_ref],
            cwd=self.base_clone_path,
            check=False,
        )
        merge_base = (mb_proc.stdout or "").strip() if mb_proc.returncode == 0 else ""
        if not merge_base:
            return False
        log_proc = self._run_git(
            ["log", "--format=%B%x1e", f"{merge_base}..{branch_ref}"],
            cwd=self.base_clone_path,
            check=False,
        )
        if log_proc.returncode != 0:
            return False
        commits = [rec.strip() for rec in (log_proc.stdout or "").split("\x1e") if rec.strip()]
        if not commits:
            return False
        for commit_msg in commits:
            lines = commit_msg.splitlines()
            subject = lines[0].strip() if lines else ""
            has_trailer = any(
                line.strip().lower().startswith("vibefab-build-step:")
                and line.strip()[len("vibefab-build-step:") :].strip()
                for line in lines
            )
            is_wip_checkpoint = include_wip_checkpoints and (
                subject.startswith(WIP_CHECKPOINT_COMMIT_PREFIX)
                or subject.startswith("wip(retry):")
                or subject.startswith("wip(pause):")
                or subject.startswith("wip(merge-sync):")
            )
            if not has_trailer and not is_wip_checkpoint:
                return False
        return True

    def _is_ancestor(self, ancestor_ref: str, descendant_ref: str) -> bool:
        proc = self._run_git(
            ["merge-base", "--is-ancestor", ancestor_ref, descendant_ref],
            cwd=self.base_clone_path,
            check=False,
        )
        return proc.returncode == 0

    def prepare_issue_workspace(
        self,
        issue_number: int,
        branch_name: str,
        base_branch: str = "main",
        is_rework: bool = False,
        *,
        resume_existing: bool = False,
    ) -> WorkspaceHandle:
        worktree_path = self.worktrees_dir / f"issue-{issue_number}"
        remote_branch = f"refs/remotes/origin/{branch_name}"
        local_branch = f"refs/heads/{branch_name}"
        base_ref = f"origin/{base_branch}"
        resumed_wip = False

        with self._git_lock:
            self._ensure_base_clone()

            if resume_existing and worktree_path.exists() and (worktree_path / ".git").exists():
                head_proc = self._run_git(
                    ["rev-parse", "--abbrev-ref", "HEAD"],
                    cwd=worktree_path,
                    check=False,
                )
                current_branch = (head_proc.stdout or "").strip()
                if head_proc.returncode == 0 and current_branch == branch_name:
                    logger.info(
                        "Reusing preserved paused worktree %s on branch %s",
                        worktree_path,
                        branch_name,
                    )
                    return WorkspaceHandle(
                        issue_number=issue_number,
                        worktree_path=worktree_path,
                        branch_name=branch_name,
                        base_branch=base_branch,
                        is_rework=is_rework,
                        conflict_info=None,
                    )

            # Clean up any stale worktree directory for this issue so we start from clean git state.
            if worktree_path.exists():
                self._run_git(
                    ["worktree", "remove", "--force", str(worktree_path)],
                    cwd=self.base_clone_path,
                    check=False,
                )
                if worktree_path.exists():
                    _force_rmtree(worktree_path)
            self._run_git(["worktree", "prune"], cwd=self.base_clone_path, check=False)

            if resume_existing and (
                self._branch_exists(local_branch) or self._branch_exists(remote_branch)
            ):
                if self._branch_exists(local_branch):
                    logger.info(
                        "Restoring paused workspace from local branch %s into %s",
                        branch_name,
                        worktree_path,
                    )
                    self._run_git(
                        ["worktree", "add", str(worktree_path), branch_name],
                        cwd=self.base_clone_path,
                    )
                else:
                    logger.info(
                        "Restoring paused workspace from remote branch origin/%s into %s",
                        branch_name,
                        worktree_path,
                    )
                    self._run_git(
                        [
                            "worktree",
                            "add",
                            "-B",
                            branch_name,
                            str(worktree_path),
                            f"origin/{branch_name}",
                        ],
                        cwd=self.base_clone_path,
                    )
                return WorkspaceHandle(
                    issue_number=issue_number,
                    worktree_path=worktree_path,
                    branch_name=branch_name,
                    base_branch=base_branch,
                    is_rework=is_rework,
                    conflict_info=None,
                )

            if is_rework and (
                self._branch_exists(remote_branch) or self._branch_exists(local_branch)
            ):
                if (
                    self._branch_exists(local_branch)
                    and self._branch_exists(remote_branch)
                    and self._is_ancestor(f"origin/{branch_name}", branch_name)
                    and self._has_resumable_step_checkpoints(
                        branch_name,
                        f"origin/{branch_name}",
                        include_wip_checkpoints=True,
                    )
                ):
                    logger.info(
                        "Preserving resumable local rework WIP/step checkpoints ahead of origin/%s on %s",
                        branch_name,
                        branch_name,
                    )
                    self._run_git(
                        ["worktree", "add", str(worktree_path), branch_name],
                        cwd=self.base_clone_path,
                    )
                    resumed_wip = True
                elif self._branch_exists(remote_branch):
                    self._run_git(
                        [
                            "worktree",
                            "add",
                            "-B",
                            branch_name,
                            str(worktree_path),
                            f"origin/{branch_name}",
                        ],
                        cwd=self.base_clone_path,
                    )
                else:
                    self._run_git(
                        ["worktree", "add", str(worktree_path), branch_name],
                        cwd=self.base_clone_path,
                    )
            elif self._branch_exists(local_branch) and self._has_resumable_step_checkpoints(
                branch_name, base_ref, include_wip_checkpoints=True
            ):
                logger.info(
                    "Preserving resumable WIP/step checkpoints on local branch %s",
                    branch_name,
                )
                self._run_git(
                    ["worktree", "add", str(worktree_path), branch_name],
                    cwd=self.base_clone_path,
                )
                resumed_wip = True
            elif self._branch_exists(remote_branch) and self._has_resumable_step_checkpoints(
                f"origin/{branch_name}", base_ref, include_wip_checkpoints=True
            ):
                logger.info(
                    "Preserving resumable WIP/step checkpoints on remote branch origin/%s",
                    branch_name,
                )
                self._run_git(
                    [
                        "worktree",
                        "add",
                        "-B",
                        branch_name,
                        str(worktree_path),
                        f"origin/{branch_name}",
                    ],
                    cwd=self.base_clone_path,
                )
                resumed_wip = True
            else:
                self._run_git(
                    ["worktree", "add", "-B", branch_name, str(worktree_path), base_ref],
                    cwd=self.base_clone_path,
                )

        conflict_info: MergeConflictInfo | None = None
        if resumed_wip and not is_rework:
            # Bring in any non-conflicting base-branch updates (e.g. `.vibefab.yml` or upstream
            # prerequisite merges). If a conflict occurs, abort and start fresh from `base_ref`
            # rather than leaving conflict markers in a non-rework build.
            merge_proc = self._run_git(
                ["merge", "--no-edit", base_ref],
                cwd=worktree_path,
                check=False,
            )
            if merge_proc.returncode != 0:
                logger.warning(
                    "Resumed WIP branch %s conflicted with %s; resetting cleanly to %s",
                    branch_name,
                    base_ref,
                    base_ref,
                )
                self._run_git(["merge", "--abort"], cwd=worktree_path, check=False)
                self._run_git(["reset", "--hard", base_ref], cwd=worktree_path, check=True)
        elif is_rework:
            # Merge origin/<base_branch> into the rework branch using zdiff3 so conflict blocks
            # include common-ancestor context. Pre-resolve purely mechanical lockfiles deterministically
            # (Tier-0); if conflicts remain, leave markers in place and capture full metrics.
            merge_proc = self._run_git(
                ["-c", "merge.conflictStyle=zdiff3", "merge", "--no-edit", base_ref],
                cwd=worktree_path,
                check=False,
            )
            if merge_proc.returncode != 0:
                auto_resolved = self._auto_resolve_mechanical_conflicts(worktree_path)
                captured = self._capture_conflicts(
                    worktree_path,
                    base_branch=base_branch,
                    merge_output=f"{merge_proc.stdout}\n{merge_proc.stderr}",
                    auto_resolved_files=auto_resolved,
                )
                if captured.has_conflicts:
                    conflict_info = captured
                elif auto_resolved:
                    # All conflicts were purely mechanical lockfiles and are now cleanly staged.
                    commit_proc = self._run_git(
                        ["commit", "--no-edit"],
                        cwd=worktree_path,
                        check=False,
                    )
                    if commit_proc.returncode != 0:
                        raise RuntimeError(
                            f"git commit --no-edit failed after Tier-0 lockfile auto-resolution: "
                            f"{commit_proc.stdout}\n{commit_proc.stderr}"
                        )
                    conflict_info = None
                else:
                    raise RuntimeError(
                        f"git merge {base_ref} failed unexpectedly: "
                        f"{merge_proc.stdout}\n{merge_proc.stderr}"
                    )

        return WorkspaceHandle(
            issue_number=issue_number,
            worktree_path=worktree_path,
            branch_name=branch_name,
            base_branch=base_branch,
            is_rework=is_rework,
            conflict_info=conflict_info,
        )

    def prepare_review_workspace(
        self,
        issue_number: int,
        branch_name: str,
        base_branch: str = "main",
        *,
        resume_existing: bool = False,
    ) -> WorkspaceHandle:
        """Check out an existing PR branch in a clean worktree for external UAT without merging main."""
        worktree_path = self.worktrees_dir / f"uat-issue-{issue_number}"
        remote_branch = f"refs/remotes/origin/{branch_name}"
        local_branch = f"refs/heads/{branch_name}"

        with self._git_lock:
            self._ensure_base_clone()

            if resume_existing and worktree_path.exists() and (worktree_path / ".git").exists():
                logger.info(
                    "Reusing preserved paused review worktree %s for branch %s",
                    worktree_path,
                    branch_name,
                )
                return WorkspaceHandle(
                    issue_number=issue_number,
                    worktree_path=worktree_path,
                    branch_name=branch_name,
                    base_branch=base_branch,
                    is_rework=False,
                    conflict_info=None,
                )

            if worktree_path.exists():
                self._run_git(
                    ["worktree", "remove", "--force", str(worktree_path)],
                    cwd=self.base_clone_path,
                    check=False,
                )
                if worktree_path.exists():
                    _force_rmtree(worktree_path)
            self._run_git(["worktree", "prune"], cwd=self.base_clone_path, check=False)

            if self._branch_exists(remote_branch):
                self._run_git(
                    [
                        "worktree",
                        "add",
                        "--detach",
                        str(worktree_path),
                        f"origin/{branch_name}",
                    ],
                    cwd=self.base_clone_path,
                )
            elif self._branch_exists(local_branch):
                self._run_git(
                    ["worktree", "add", "--detach", str(worktree_path), branch_name],
                    cwd=self.base_clone_path,
                )
            else:
                raise RuntimeError(
                    f"Cannot prepare UAT workspace: branch '{branch_name}' not found on origin or locally."
                )

        return WorkspaceHandle(
            issue_number=issue_number,
            worktree_path=worktree_path,
            branch_name=branch_name,
            base_branch=base_branch,
            is_rework=False,
            conflict_info=None,
        )

    def _terminate_process_group(self, proc: subprocess.Popen[str], *, grace_seconds: float = 2.0) -> None:
        """Terminate a spawned subprocess and its entire process group so no orphan children leak."""
        if os.name == "posix":
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            if proc.poll() is None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=grace_seconds)
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        else:
            with contextlib.suppress(OSError):
                proc.terminate()
            if proc.poll() is None:
                try:
                    proc.wait(timeout=grace_seconds)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(OSError):
                        proc.kill()

    def run_command(
        self,
        handle: WorkspaceHandle,
        command: str,
        name: str = "shell",
        timeout_seconds: int = 120,
    ) -> CommandEvidence:
        validate_shell_command(command, handle.worktree_path)
        started = time.monotonic()
        cmd_env = build_command_env()
        bash_path = shutil.which("bash")
        use_posix_pg = os.name == "posix"
        if bash_path:
            proc: subprocess.Popen[str] = subprocess.Popen(
                [bash_path, "-o", "pipefail", "-c", command],
                cwd=str(handle.worktree_path),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=cmd_env,
                start_new_session=use_posix_pg,
            )
        else:
            proc = subprocess.Popen(
                command,
                shell=True,
                cwd=str(handle.worktree_path),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=cmd_env,
                start_new_session=use_posix_pg,
            )

        try:
            stdout, stderr = proc.communicate(timeout=timeout_seconds)
            elapsed = round(time.monotonic() - started, 3)
            return CommandEvidence(
                name=name,
                command=command,
                exit_code=proc.returncode if proc.returncode is not None else 1,
                stdout=(stdout or "")[-12000:],
                stderr=(stderr or "")[-12000:],
                duration_seconds=elapsed,
            )
        except subprocess.TimeoutExpired:
            self._terminate_process_group(proc)
            partial_stdout = ""
            try:
                out, _err = proc.communicate(timeout=2)
                partial_stdout = out or ""
            except (subprocess.TimeoutExpired, OSError, ValueError):
                pass
            elapsed = round(time.monotonic() - started, 3)
            return CommandEvidence(
                name=name,
                command=command,
                exit_code=124,
                stdout=partial_stdout[-4000:],
                stderr=f"Command timed out after {timeout_seconds}s",
                duration_seconds=elapsed,
            )
        finally:
            # Ensure no orphaned background child (e.g., a hanging `cargo test` binary holding
            # `target/.cargo-lock`) outlives the command even if the shell itself exited.
            if use_posix_pg:
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=2)

    def get_diff(self, handle: WorkspaceHandle, against_base: bool = True) -> str:
        # Compute the net diff of the current working tree against merge-base(origin/<base>, HEAD)
        # so rework edits supersede stale hunks from earlier commits, and exclude noisy lockfiles.
        lockfile_excludes = [
            ":(exclude)Cargo.lock",
            ":(exclude)package-lock.json",
            ":(exclude)yarn.lock",
            ":(exclude)pnpm-lock.yaml",
            ":(exclude)poetry.lock",
            ":(exclude)uv.lock",
        ]
        chunks: list[str] = []
        if against_base:
            mb = self._run_git(
                ["merge-base", f"origin/{handle.base_branch}", "HEAD"],
                cwd=handle.worktree_path,
                check=False,
            )
            diff_target = (
                mb.stdout.strip()
                if mb.returncode == 0 and mb.stdout.strip()
                else f"origin/{handle.base_branch}"
            )
            net_diff = self._run_git(
                ["diff", diff_target, "--", ".", *lockfile_excludes],
                cwd=handle.worktree_path,
                check=False,
            )
            if net_diff.stdout.strip():
                chunks.append(net_diff.stdout.strip())
        else:
            wt_diff = self._run_git(
                ["diff", "HEAD", "--", ".", *lockfile_excludes],
                cwd=handle.worktree_path,
                check=False,
            )
            if wt_diff.stdout.strip():
                chunks.append(wt_diff.stdout.strip())

        untracked = self._run_git(
            ["ls-files", "--others", "--exclude-standard"],
            cwd=handle.worktree_path,
            check=False,
        )
        for rel_path in [line.strip() for line in untracked.stdout.splitlines() if line.strip()]:
            if _is_ephemeral_build_artifact(rel_path, handle.worktree_path):
                continue
            if Path(rel_path).name in {
                "Cargo.lock",
                "package-lock.json",
                "yarn.lock",
                "pnpm-lock.yaml",
                "poetry.lock",
                "uv.lock",
            }:
                continue
            file_path = handle.worktree_path / rel_path
            if file_path.is_file():
                content = file_path.read_text(encoding="utf-8", errors="replace")[:4000]
                chunks.append(f"--- /dev/null\n+++ b/{rel_path}\n{content}")

        return "\n\n".join(chunks)

    def get_changed_files(self, handle: WorkspaceHandle) -> list[str]:
        """Return sorted list of files added or modified vs base branch and working tree."""
        changed: set[str] = set()
        for git_args in (
            ["diff", "--name-only", f"origin/{handle.base_branch}...HEAD"],
            ["diff", "--name-only", "HEAD"],
            ["ls-files", "--others", "--exclude-standard"],
        ):
            proc = self._run_git(git_args, cwd=handle.worktree_path, check=False)
            for line in proc.stdout.splitlines():
                rel = line.strip()
                if rel and not _is_ephemeral_build_artifact(rel, handle.worktree_path):
                    changed.add(rel)
        return sorted(changed)

    def get_status(self, handle: WorkspaceHandle) -> str:
        proc = self._run_git(["status", "--short"], cwd=handle.worktree_path, check=False)
        return proc.stdout.strip()

    def get_recent_commits(self, handle: WorkspaceHandle, limit: int = 10) -> str:
        proc = self._run_git(
            ["log", "--oneline", "-n", str(limit)],
            cwd=handle.worktree_path,
            check=False,
        )
        return proc.stdout.strip()

    def find_unresolved_conflicts(self, handle: WorkspaceHandle) -> list[str]:
        """Detect leftover conflict markers in unmerged or modified files in the worktree."""
        candidate_paths: set[str] = set()
        unmerged_proc = self._run_git(
            ["diff", "--name-only", "--diff-filter=U"],
            cwd=handle.worktree_path,
            check=False,
        )
        for line in unmerged_proc.stdout.splitlines():
            if line.strip():
                candidate_paths.add(line.strip())

        status_proc = self._run_git(
            ["status", "--porcelain"],
            cwd=handle.worktree_path,
            check=False,
        )
        for line in status_proc.stdout.splitlines():
            if len(line) < 4:
                continue
            rel_path = line[3:].strip().split(" -> ")[-1]
            if rel_path:
                candidate_paths.add(rel_path)

        unresolved: set[str] = set()
        for rel_path in candidate_paths:
            full_path = handle.worktree_path / rel_path
            if not full_path.is_file():
                continue
            try:
                text = full_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if _CONFLICT_MARKER_RE.search(text):
                unresolved.add(rel_path)

        return sorted(unresolved)

    def _merge_in_progress(self, handle: WorkspaceHandle) -> bool:
        proc = self._run_git(
            ["rev-parse", "--verify", "--quiet", "MERGE_HEAD"],
            cwd=handle.worktree_path,
            check=False,
        )
        return proc.returncode == 0

    def snapshot_worktree(self, handle: WorkspaceHandle) -> str:
        """Capture the full working tree (tracked + untracked) as a git tree SHA without committing.

        Uses an isolated temporary `GIT_INDEX_FILE` so neither `HEAD` nor the live index is modified,
        and excludes ephemeral build-cache directories (`target/`, `node_modules/`, `.venv/`).
        """
        if self._merge_in_progress(handle):
            return ""
        excludes = [f":(exclude){d}" for d in sorted(_EPHEMERAL_BUILD_DIRS)]
        if (handle.worktree_path / "Cargo.toml").is_file() or (handle.worktree_path / "target").is_dir():
            excludes.append(":(exclude)target")
        with tempfile.TemporaryDirectory(prefix="vf-snap-") as tmp_dir:
            tmp_index = str(Path(tmp_dir) / "index")
            env = {"GIT_INDEX_FILE": tmp_index}
            self._run_git(
                ["read-tree", "HEAD"],
                cwd=handle.worktree_path,
                check=False,
                extra_env=env,
            )
            add_proc = self._run_git(
                ["add", "-A", "--", ".", *excludes],
                cwd=handle.worktree_path,
                check=False,
                extra_env=env,
            )
            if add_proc.returncode != 0:
                return ""
            tree_proc = self._run_git(
                ["write-tree"],
                cwd=handle.worktree_path,
                check=False,
                extra_env=env,
            )
            if tree_proc.returncode != 0:
                return ""
            return (tree_proc.stdout or "").strip()

    def restore_worktree(self, handle: WorkspaceHandle, tree_sha: str) -> bool:
        """Restore working-tree files to a previously captured git commit or tree SHA.

        When given a real commit SHA (state-machine checkpoint commit), resets `HEAD` and
        working files cleanly via `git reset --hard <commit>`. Preserves gitignored and
        ephemeral build-cache directories (`target/`, `node_modules/`, `.venv/`) so
        incremental rebuilds stay fast.
        """
        sha = (tree_sha or "").strip()
        if not sha or self._merge_in_progress(handle):
            return False
        obj_type_proc = self._run_git(
            ["cat-file", "-t", sha],
            cwd=handle.worktree_path,
            check=False,
        )
        obj_type = (obj_type_proc.stdout or "").strip() if obj_type_proc.returncode == 0 else ""
        if obj_type == "commit":
            reset_proc = self._run_git(
                ["reset", "--hard", sha],
                cwd=handle.worktree_path,
                check=False,
            )
            if reset_proc.returncode != 0:
                return False
            clean_args = ["clean", "-fd"]
            for d in (*sorted(_EPHEMERAL_BUILD_DIRS), "target"):
                clean_args.extend(["-e", d])
            self._run_git(clean_args, cwd=handle.worktree_path, check=False)
            return True

        rt = self._run_git(
            ["read-tree", "--reset", "-u", sha],
            cwd=handle.worktree_path,
            check=False,
        )
        if rt.returncode != 0:
            return False
        clean_args = ["clean", "-fd"]
        for d in (*sorted(_EPHEMERAL_BUILD_DIRS), "target"):
            clean_args.extend(["-e", d])
        self._run_git(clean_args, cwd=handle.worktree_path, check=False)
        self._run_git(["reset", "--mixed", "HEAD"], cwd=handle.worktree_path, check=False)
        return True

    def commit_all(self, handle: WorkspaceHandle, message: str) -> bool:
        """Stage all changes and commit (completing an in-progress merge commit if present)."""
        # First check for leftover conflict markers in file contents before staging.
        status_proc = self._run_git(
            ["status", "--porcelain"], cwd=handle.worktree_path, check=False
        )
        marker_files: list[str] = []
        for line in status_proc.stdout.splitlines():
            if len(line) < 4:
                continue
            rel_path = line[3:].strip().split(" -> ")[-1]
            full_path = handle.worktree_path / rel_path
            if full_path.is_file():
                text = full_path.read_text(encoding="utf-8", errors="replace")
                if _CONFLICT_MARKER_RE.search(text):
                    marker_files.append(rel_path)

        if marker_files:
            raise RuntimeError(
                f"Cannot commit while conflict markers remain in: {', '.join(sorted(marker_files))}"
            )

        self._run_git(["add", "-A"], cwd=handle.worktree_path)

        # Never commit newly-added ephemeral build/cache artifacts (e.g. Cargo `target/`,
        # `node_modules/`, `__pycache__/`) even on greenfield repos without `.gitignore` yet.
        added_proc = self._run_git(
            ["diff", "--cached", "--name-only", "--diff-filter=A"],
            cwd=handle.worktree_path,
            check=False,
        )
        ephemeral_staged = [
            rel.strip()
            for rel in added_proc.stdout.splitlines()
            if rel.strip() and _is_ephemeral_build_artifact(rel.strip(), handle.worktree_path)
        ]
        if ephemeral_staged:
            # Batch unstage in chunks to stay well under OS argv limits.
            for idx in range(0, len(ephemeral_staged), 200):
                self._run_git(
                    ["reset", "-q", "HEAD", "--", *ephemeral_staged[idx : idx + 200]],
                    cwd=handle.worktree_path,
                    check=False,
                )
            logger.info(
                "Skipped staging %d ephemeral build artifact file(s) during commit_all",
                len(ephemeral_staged),
            )

        merging = self._merge_in_progress(handle)
        staged = self._run_git(
            ["diff", "--cached", "--quiet"], cwd=handle.worktree_path, check=False
        )
        if staged.returncode == 0 and not merging:
            return False

        self._run_git(["commit", "-m", message], cwd=handle.worktree_path)
        return True

    def push_branch(
        self,
        handle: WorkspaceHandle,
        *,
        force_with_lease: bool = False,
    ) -> None:
        if handle.branch_name in {"main", "master", handle.base_branch}:
            raise SafetyViolationError(
                f"Refusing to push directly to protected branch '{handle.branch_name}'"
            )
        push_args = ["push"]
        if force_with_lease:
            push_args.append("--force-with-lease")
        push_args.extend(["-u", "origin", f"HEAD:refs/heads/{handle.branch_name}"])
        self._run_git(
            push_args,
            cwd=handle.worktree_path,
            use_network_auth=True,
        )

    def sync_branch_with_base(
        self,
        handle: WorkspaceHandle,
    ) -> tuple[bool, bool, MergeConflictInfo | None]:
        """Fetch latest `origin/<base_branch>` and merge it if the PR branch has drifted behind.

        Returns `(drifted, clean, conflict_info)`:
        - `(False, True, None)` when `origin/<base_branch>` is already an ancestor of `HEAD`.
        - `(True, True, None)` when `origin/<base_branch>` moved ahead and merged cleanly.
        - `(True, False, conflict_info)` when merging `origin/<base_branch>` produced conflicts
          (aborts the in-progress merge so the worktree stays clean).
        """
        base_ref = f"origin/{handle.base_branch}"
        with self._git_lock:
            self._ensure_base_clone()
        ancestor_proc = self._run_git(
            ["merge-base", "--is-ancestor", base_ref, "HEAD"],
            cwd=handle.worktree_path,
            check=False,
        )
        if ancestor_proc.returncode == 0:
            return (False, True, None)

        merge_proc = self._run_git(
            ["-c", "merge.conflictStyle=zdiff3", "merge", "--no-edit", base_ref],
            cwd=handle.worktree_path,
            check=False,
        )
        if merge_proc.returncode == 0:
            return (True, True, None)

        auto_resolved = self._auto_resolve_mechanical_conflicts(handle.worktree_path)
        captured = self._capture_conflicts(
            handle.worktree_path,
            base_branch=handle.base_branch,
            merge_output=f"{merge_proc.stdout}\n{merge_proc.stderr}",
            auto_resolved_files=auto_resolved,
        )
        if not captured.has_conflicts and auto_resolved:
            commit_proc = self._run_git(
                ["commit", "--no-edit"],
                cwd=handle.worktree_path,
                check=False,
            )
            if commit_proc.returncode == 0:
                return (True, True, None)
        self._run_git(["merge", "--abort"], cwd=handle.worktree_path, check=False)
        return (True, False, captured)

    def cleanup_workspace(self, handle: WorkspaceHandle) -> None:
        reclaimed_bytes = 0
        with self._git_lock:
            if handle.worktree_path.exists():
                reclaimed_bytes = _dir_size_bytes(handle.worktree_path)
                if (self.base_clone_path / ".git").exists():
                    self._run_git(
                        ["worktree", "remove", "--force", str(handle.worktree_path)],
                        cwd=self.base_clone_path,
                        check=False,
                    )
                if handle.worktree_path.exists():
                    _force_rmtree(handle.worktree_path)

            if (self.base_clone_path / ".git").exists():
                self._run_git(["worktree", "prune"], cwd=self.base_clone_path, check=False)
                # Delete local tracking branch so git gc can reclaim objects for completed/abandoned runs,
                # unless explicitly preserved (e.g. WIP checkpoint saved before escalation).
                has_step_checkpoints = bool(
                    handle.branch_name
                    and handle.branch_name not in {"main", "master", handle.base_branch}
                    and (
                        self._has_resumable_step_checkpoints(
                            handle.branch_name,
                            f"origin/{handle.base_branch}",
                            include_wip_checkpoints=True,
                        )
                        or (
                            self._branch_exists(f"refs/remotes/origin/{handle.branch_name}")
                            and self._is_ancestor(f"origin/{handle.branch_name}", handle.branch_name)
                            and self._has_resumable_step_checkpoints(
                                handle.branch_name,
                                f"origin/{handle.branch_name}",
                                include_wip_checkpoints=True,
                            )
                        )
                    )
                )
                if (
                    not handle.preserve_branch
                    and not has_step_checkpoints
                    and handle.branch_name
                    and handle.branch_name
                    not in {
                        "main",
                        "master",
                        handle.base_branch,
                    }
                ):
                    self._run_git(
                        ["branch", "-D", handle.branch_name],
                        cwd=self.base_clone_path,
                        check=False,
                    )
                elif (handle.preserve_branch or has_step_checkpoints) and handle.branch_name:
                    logger.info(
                        "Preserved local WIP branch '%s' for recovery/rework after worktree removal",
                        handle.branch_name,
                    )
                self._run_git(
                    ["gc", "--auto", "--quiet"],
                    cwd=self.base_clone_path,
                    check=False,
                )

        if reclaimed_bytes > 0:
            logger.info(
                "Cleaned up worktree %s (reclaimed %.2f MB)",
                handle.worktree_path,
                reclaimed_bytes / (1024 * 1024),
            )


def _checked_out_branches(repo_dir: Path) -> set[str]:
    """Return local branch names currently checked out across the base clone and active worktrees."""
    proc = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    branches: set[str] = set()
    for line in proc.stdout.splitlines():
        if line.startswith("branch refs/heads/"):
            branches.add(line.removeprefix("branch refs/heads/").strip())
    return branches


def prune_orphaned_worktrees(
    workspaces_dir: Path,
    keep_paths: Collection[Path] | None = None,
    *,
    keep_wip_branches: bool = True,
) -> WorktreeCleanupResult:
    """Remove leftover issue/UAT worktrees and stale local `factory/*` branches across all repos.

    When `keep_wip_branches` is True (the default), local `factory/*` branches whose HEAD commit
    is an escalation WIP checkpoint (`wip: checkpoint before escalation ...`) are preserved so
    UI restarts and periodic daemon GC do not erase recoverable work before a rework launch.
    """
    result = WorktreeCleanupResult()
    root = workspaces_dir.resolve()
    if not root.is_dir():
        return result

    keep_resolved = {p.resolve() for p in (keep_paths or ())}

    for repo_dir in sorted(root.iterdir()):
        if not repo_dir.is_dir():
            continue
        base_clone = repo_dir / "repo"
        worktrees_dir = repo_dir / "worktrees"
        has_git = (base_clone / ".git").exists()

        if worktrees_dir.is_dir():
            for wt_entry in sorted(worktrees_dir.iterdir()):
                if wt_entry.resolve() in keep_resolved:
                    continue
                size_bytes = _dir_size_bytes(wt_entry)
                if has_git:
                    subprocess.run(
                        ["git", "worktree", "remove", "--force", str(wt_entry)],
                        cwd=str(base_clone),
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=60,
                    )
                if wt_entry.exists() or wt_entry.is_symlink():
                    try:
                        _force_rmtree(wt_entry)
                    except OSError as exc:
                        logger.warning("Failed to remove orphaned worktree %s: %s", wt_entry, exc)
                        continue
                result.removed_worktrees.append(str(wt_entry))
                result.reclaimed_bytes += size_bytes

        if has_git:
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=str(base_clone),
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            in_use = _checked_out_branches(base_clone)
            branch_proc = subprocess.run(
                [
                    "git",
                    "for-each-ref",
                    "--format=%(refname:short)\t%(subject)\t%(trailers:key=VibeFab-Build-Step,valueonly,separator=,)",
                    "refs/heads/vibefab/",
                    "refs/heads/factory/",
                ],
                cwd=str(base_clone),
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            for raw_line in branch_proc.stdout.splitlines():
                if not raw_line.strip():
                    continue
                parts = raw_line.split("\t")
                branch = parts[0].strip() if len(parts) >= 1 else ""
                subject = parts[1].strip() if len(parts) >= 2 else ""
                step_trailer = parts[2].strip() if len(parts) >= 3 else ""
                if not branch or branch in in_use or branch in {"main", "master"}:
                    continue
                is_wip_or_step = (
                    subject.startswith(WIP_CHECKPOINT_COMMIT_PREFIX)
                    or subject.startswith("wip(step-")
                    or subject.startswith("wip(pause):")
                    or subject.startswith("wip(retry):")
                    or subject.startswith("wip(merge-sync):")
                    or bool(step_trailer)
                )
                if keep_wip_branches and is_wip_or_step:
                    result.preserved_wip_branches.append(branch)
                    continue
                del_proc = subprocess.run(
                    ["git", "branch", "-D", branch],
                    cwd=str(base_clone),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                if del_proc.returncode == 0:
                    result.deleted_branches.append(branch)

            subprocess.run(
                ["git", "gc", "--auto", "--quiet"],
                cwd=str(base_clone),
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )

    if result.removed_worktrees or result.deleted_branches or result.preserved_wip_branches:
        wip_note = (
            f"; preserved {len(result.preserved_wip_branches)} WIP checkpoint branch(es)"
            if result.preserved_wip_branches
            else ""
        )
        logger.info(
            "Pruned %d orphaned worktree(s) and %d stale local branch(es) (reclaimed %.2f MB)%s",
            len(result.removed_worktrees),
            len(result.deleted_branches),
            result.reclaimed_mb,
            wip_note,
        )
    return result
