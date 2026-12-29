"""Containerized WorkspaceRunner backed by Docker or Podman with host-owned git."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from vibefab.config import (
    ResolvedSandboxConfig,
    is_secret_env_var,
)
from vibefab.models import CommandEvidence
from vibefab.safety import (
    EnvironmentToolchainError,
    resolve_safe_path,
    validate_shell_command,
)
from vibefab.workspace.base import WorkspaceHandle
from vibefab.workspace.git_worktree import GitWorktreeRunner

logger = logging.getLogger(__name__)

MANAGED_LABEL_KEY = "vibefab.managed"
MANAGED_LABEL = f"{MANAGED_LABEL_KEY}=true"
LEGACY_MANAGED_LABEL_KEY = "softwarefactory.managed"
LEGACY_MANAGED_LABEL = f"{LEGACY_MANAGED_LABEL_KEY}=true"

_CACHE_MOUNTS: dict[str, tuple[str, str]] = {
    "cargo": ("/cache/cargo", "CARGO_HOME"),
    "npm": ("/cache/npm", "NPM_CONFIG_CACHE"),
    "pip": ("/cache/pip", "PIP_CACHE_DIR"),
}

_XVFB_STEP_NAMES: frozenset[str] = frozenset(
    {
        "test",
        "ui_test",
        "ui_verification",
        "ui_smoke",
        "desktop_ui",
        "desktop_start",
        "desktop_test",
        "e2e",
        "gui",
    }
)

_XVFB_COMMAND_RE = re.compile(
    r"\b(?:cargo\s+test|cargo\s+run|pytest|npm\s+test|npm\s+run\s+(?:test|e2e|tauri|dev)|"
    r"playwright|tauri|electron|verify-ui|veil-desktop)\b",
    re.IGNORECASE,
)

_SHELL_EXEC_SHIM = (
    'mkdir -p /tmp/sf-home/.cache /tmp/sf-home/.config; '
    'if command -v bash >/dev/null 2>&1; then exec bash -o pipefail -c "$1"; '
    'else exec sh -c "$1"; fi'
)


def should_wrap_xvfb(command: str, name: str = "shell") -> bool:
    """Determine whether a command should be wrapped with `xvfb-run` when `sandbox.xvfb=true`."""
    stripped = command.strip()
    if not stripped:
        return False
    if stripped.startswith("xvfb-run ") or "xvfb-run " in stripped.split("&&", 1)[0]:
        return False
    if name.strip().lower() in _XVFB_STEP_NAMES:
        return True
    return bool(_XVFB_COMMAND_RE.search(stripped))


def _sanitize_slug(raw: str, max_len: int = 32) -> str:
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", raw.lower()).strip("-._")
    return (cleaned or "repo")[:max_len]


def compute_dockerfile_image_tag(repo_slug: str, repo_path: Path, dockerfile_rel: str) -> str:
    """Compute a deterministic content-hashed image tag for a repository Dockerfile."""
    dockerfile_path = resolve_safe_path(repo_path, dockerfile_rel)
    if not dockerfile_path.is_file():
        raise EnvironmentToolchainError(
            f"Configured sandbox Dockerfile '{dockerfile_rel}' was not found in repository."
        )
    hasher = hashlib.sha256()
    hasher.update(dockerfile_rel.encode("utf-8"))
    hasher.update(b"\x00")
    hasher.update(dockerfile_path.read_bytes())
    dockerignore = repo_path / ".dockerignore"
    if dockerignore.is_file():
        hasher.update(b"\x00dockerignore\x00")
        hasher.update(dockerignore.read_bytes())
    digest = hasher.hexdigest()[:12]
    safe_slug = _sanitize_slug(repo_slug, max_len=28)
    return f"vibefab-sandbox-{safe_slug}:{digest}"


def _host_uid_gid() -> tuple[int, int] | None:
    if os.name != "posix":
        return None
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if getuid is None or getgid is None:
        return None
    return int(getuid()), int(getgid())


def prune_orphaned_containers(
    runtime_binary: str = "docker",
    keep_container_ids: Collection[str] | None = None,
) -> list[str]:
    """Remove leftover containers labeled `vibefab.managed=true` (or legacy `softwarefactory.managed=true`)."""
    if shutil.which(runtime_binary) is None:
        return []
    keep = {cid.strip() for cid in (keep_container_ids or ()) if cid and cid.strip()}
    candidates: list[str] = []
    seen: set[str] = set()
    for label in (MANAGED_LABEL, LEGACY_MANAGED_LABEL):
        try:
            proc = subprocess.run(
                [runtime_binary, "ps", "-a", "-q", "--filter", f"label={label}"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.debug("Skipping orphan container prune (%s unavailable): %s", runtime_binary, exc)
            return []

        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines():
            cid = line.strip()
            if cid and cid not in seen:
                seen.add(cid)
                candidates.append(cid)

    to_remove = [
        cid
        for cid in candidates
        if cid not in keep and not any(cid.startswith(k) or k.startswith(cid) for k in keep)
    ]
    if not to_remove:
        return []

    try:
        subprocess.run(
            [runtime_binary, "rm", "-f", *to_remove],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        logger.info(
            "Pruned %d orphaned sandbox container(s) via %s", len(to_remove), runtime_binary
        )
        return to_remove
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Failed to remove orphaned sandbox containers: %s", exc)
        return []


class DockerWorkspaceRunner:
    """Runs commands inside an ephemeral Docker/Podman container while host owns git & credentials."""

    is_containerized: bool = True

    def __init__(
        self,
        git_runner: GitWorktreeRunner,
        sandbox_config: ResolvedSandboxConfig,
        *,
        repo_slug: str = "target",
        run_id: str = "",
        host_env: Mapping[str, str] | None = None,
        build_timeout_seconds: int = 900,
    ) -> None:
        if not sandbox_config.is_containerized:
            raise ValueError(
                f"DockerWorkspaceRunner requires backend 'docker' or 'podman', got '{sandbox_config.backend}'"
            )
        self._git = git_runner
        self.sandbox_config = sandbox_config
        self.runtime_binary = sandbox_config.runtime_binary
        self.repo_slug = repo_slug
        self.run_id = run_id
        self._host_env = host_env
        self._build_timeout_seconds = build_timeout_seconds
        self._resolved_image_tag: str | None = None
        self._preflight_done = False
        self._podman_rootless: bool | None = None

    def _run_runtime(
        self,
        args: list[str],
        *,
        timeout: int = 60,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.runtime_binary, *args],
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
        )

    def _check_daemon(self) -> None:
        if shutil.which(self.runtime_binary) is None:
            raise EnvironmentToolchainError(
                f"Container runtime '{self.runtime_binary}' was not found on PATH "
                f"(required by sandbox.backend='{self.sandbox_config.backend}')."
            )
        info_args = (
            ["info", "--format", "{{.Version.Version}} {{.Host.Security.Rootless}}"]
            if self.sandbox_config.backend == "podman"
            else ["info", "--format", "{{.ServerVersion}}"]
        )
        try:
            info = self._run_runtime(info_args, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EnvironmentToolchainError(
                f"Container runtime '{self.runtime_binary}' failed to respond: {exc}"
            ) from exc
        if info.returncode != 0:
            detail = (info.stderr or info.stdout).strip()[:400]
            raise EnvironmentToolchainError(
                f"Container daemon ({self.runtime_binary}) is not reachable (exit {info.returncode})"
                + (f": {detail}" if detail else ".")
            )
        if self.sandbox_config.backend == "podman":
            parts = (info.stdout or "").strip().split()
            if len(parts) >= 2 and parts[1].lower() in {"true", "false"}:
                self._podman_rootless = parts[1].lower() == "true"

    def _ensure_image(self, repo_path: Path | None = None) -> tuple[str, bool, bool]:
        """Resolve, build (if custom Dockerfile), or pull the sandbox image."""
        built = False
        pulled = False

        if self.sandbox_config.dockerfile:
            if repo_path is None:
                raise EnvironmentToolchainError(
                    f"Cannot build sandbox Dockerfile '{self.sandbox_config.dockerfile}' without a repository checkout."
                )
            image_tag = compute_dockerfile_image_tag(
                self.repo_slug, repo_path, self.sandbox_config.dockerfile
            )
            inspect = self._run_runtime(["image", "inspect", image_tag], timeout=20)
            if inspect.returncode != 0:
                dockerfile_path = resolve_safe_path(repo_path, self.sandbox_config.dockerfile)
                logger.info(
                    "Building sandbox image %s from %s...",
                    image_tag,
                    self.sandbox_config.dockerfile,
                )
                try:
                    build_proc = self._run_runtime(
                        [
                            "build",
                            "-f",
                            str(dockerfile_path),
                            "-t",
                            image_tag,
                            str(repo_path),
                        ],
                        timeout=self._build_timeout_seconds,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise EnvironmentToolchainError(
                        f"Building sandbox image '{image_tag}' timed out after {self._build_timeout_seconds}s"
                    ) from exc
                if build_proc.returncode != 0:
                    detail = (build_proc.stderr or build_proc.stdout).strip()[-800:]
                    raise EnvironmentToolchainError(
                        f"Failed to build sandbox Dockerfile '{self.sandbox_config.dockerfile}' "
                        f"(exit {build_proc.returncode}): {detail}"
                    )
                built = True
            return image_tag, built, pulled

        image_tag = self.sandbox_config.image
        if not image_tag:
            raise EnvironmentToolchainError(
                "Sandbox image is not configured (set `sandbox.image` or `sandbox.dockerfile`)."
            )

        inspect = self._run_runtime(["image", "inspect", image_tag], timeout=20)
        needs_pull = (
            self.sandbox_config.pull_policy == "always"
            or (inspect.returncode != 0 and self.sandbox_config.pull_policy != "never")
        )
        if needs_pull:
            logger.info("Pulling sandbox image %s via %s...", image_tag, self.runtime_binary)
            try:
                pull_proc = self._run_runtime(["pull", image_tag], timeout=600)
            except subprocess.TimeoutExpired as exc:
                raise EnvironmentToolchainError(
                    f"Pulling sandbox image '{image_tag}' timed out"
                ) from exc
            if pull_proc.returncode != 0:
                detail = (pull_proc.stderr or pull_proc.stdout).strip()[-600:]
                raise EnvironmentToolchainError(
                    f"Failed to pull sandbox image '{image_tag}' (exit {pull_proc.returncode}): {detail}"
                )
            pulled = True
        elif inspect.returncode != 0:
            raise EnvironmentToolchainError(
                f"Sandbox image '{image_tag}' is not present locally and pull_policy='never'."
            )

        return image_tag, built, pulled

    def _verify_xvfb_in_image(self, image_tag: str) -> None:
        proc = self._run_runtime(
            [
                "run",
                "--rm",
                "--network=none",
                "--entrypoint",
                "sh",
                image_tag,
                "-c",
                "command -v xvfb-run",
            ],
            timeout=30,
        )
        if proc.returncode != 0:
            raise EnvironmentToolchainError(
                f"Sandbox image '{image_tag}' does not have `xvfb-run` installed "
                "(required because `sandbox.xvfb: true`). Install `xvfb` in the image or "
                "set `sandbox.xvfb: false`."
            )

    def preflight(self, repo_path: Path | None = None) -> dict[str, Any]:
        """Verify container daemon reachability, image availability/build, and xvfb presence."""
        self._check_daemon()
        image_tag, built, pulled = self._ensure_image(repo_path=repo_path)
        xvfb_verified = False
        if self.sandbox_config.xvfb:
            self._verify_xvfb_in_image(image_tag)
            xvfb_verified = True
        self._resolved_image_tag = image_tag
        self._preflight_done = True
        return {
            "backend": self.sandbox_config.backend,
            "runtime_binary": self.runtime_binary,
            "image": image_tag,
            "built": built,
            "pulled": pulled,
            "xvfb_verified": xvfb_verified,
        }

    def _cache_volume_name(self, cache_kind: str) -> str:
        repo_hash = hashlib.sha256(self.repo_slug.encode("utf-8")).hexdigest()[:10]
        return f"sf-cache-{repo_hash}-{cache_kind}"

    def _ensure_cache_volume(self, cache_kind: str, image_tag: str) -> tuple[str, str, str]:
        mount_path, env_var = _CACHE_MOUNTS[cache_kind]
        vol_name = self._cache_volume_name(cache_kind)
        inspect = self._run_runtime(["volume", "inspect", vol_name], timeout=15)
        if inspect.returncode != 0:
            self._run_runtime(
                ["volume", "create", "--label", MANAGED_LABEL, vol_name],
                timeout=15,
            )
            uid_gid = _host_uid_gid()
            if uid_gid is not None and uid_gid[0] != 0 and self.sandbox_config.backend == "docker":
                uid, gid = uid_gid
                # Ensure freshly created named volume is writable by the host UID/GID.
                self._run_runtime(
                    [
                        "run",
                        "--rm",
                        "--network=none",
                        "--user",
                        "0:0",
                        "--entrypoint",
                        "sh",
                        "-v",
                        f"{vol_name}:{mount_path}",
                        image_tag,
                        "-c",
                        f"chown {uid}:{gid} {mount_path} && chmod 0775 {mount_path}",
                    ],
                    timeout=30,
                )
        return vol_name, mount_path, env_var

    def _build_start_command(
        self,
        handle: WorkspaceHandle,
        image_tag: str,
        container_name: str,
    ) -> list[str]:
        cfg = self.sandbox_config
        cmd: list[str] = [
            self.runtime_binary,
            "run",
            "-d",
            "--name",
            container_name,
            "--init",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--cpus",
            str(cfg.cpus),
            "--memory",
            cfg.memory,
            "--pids-limit",
            str(cfg.pids_limit),
            "--network",
            cfg.network,
            "--label",
            MANAGED_LABEL,
            "--label",
            f"vibefab.issue={handle.issue_number}",
            "--label",
            f"vibefab.repo={self.repo_slug}",
        ]
        if self.run_id:
            cmd.extend(["--label", f"vibefab.run_id={self.run_id}"])

        uid_gid = _host_uid_gid()
        if cfg.backend == "podman":
            is_rootless = (
                self._podman_rootless
                if self._podman_rootless is not None
                else (uid_gid is not None and uid_gid[0] != 0)
            )
            if is_rootless:
                # Rootless Podman maps container 0:0 directly to the host user's UID:GID.
                # Passing `--user 0:0` overrides non-root image USER directives so bind-mounted
                # /workspace and cache volumes stay host-owned & writable without triggering
                # `--userns=keep-id` rootfs remount-private failures under AppArmor + runc,
                # while `--cap-drop=ALL` and `--security-opt=no-new-privileges` keep CapEff=0.
                cmd.extend(["--user", "0:0"])
            elif uid_gid is not None:
                uid, gid = uid_gid
                cmd.extend(["--user", f"{uid}:{gid}"])
        elif uid_gid is not None:
            uid, gid = uid_gid
            cmd.extend(["--user", f"{uid}:{gid}"])

        # Bind-mount ONLY the issue's worktree directory at /workspace.
        # Never mount ~/.ssh, host git config, or base clone credentials.
        worktree_abs = str(handle.worktree_path.resolve())
        cmd.extend(["-v", f"{worktree_abs}:/workspace", "-w", "/workspace"])

        # Writable non-root home & temp caches inside container.
        cmd.extend(
            [
                "-e",
                "HOME=/tmp/sf-home",
                "-e",
                "XDG_CACHE_HOME=/tmp/sf-home/.cache",
                "-e",
                "XDG_CONFIG_HOME=/tmp/sf-home/.config",
                "-e",
                "PYTHONDONTWRITEBYTECODE=1",
            ]
        )

        # Optional opt-in named cache volumes.
        for cache_kind in cfg.mount_caches:
            if cache_kind not in _CACHE_MOUNTS:
                continue
            vol_name, mount_path, env_var = self._ensure_cache_volume(cache_kind, image_tag)
            cmd.extend(["-v", f"{vol_name}:{mount_path}", "-e", f"{env_var}={mount_path}"])

        # Explicit allowlist of non-secret env vars only.
        source_env = os.environ if self._host_env is None else self._host_env
        for key in cfg.env_passthrough:
            if is_secret_env_var(key):
                continue
            val = source_env.get(key)
            if val is not None:
                cmd.extend(["-e", f"{key}={val}"])

        cmd.extend(
            [
                "--entrypoint",
                "sh",
                image_tag,
                "-c",
                "mkdir -p /tmp/sf-home/.cache /tmp/sf-home/.config && "
                "trap 'exit 0' TERM INT; while :; do sleep 3600 & wait $!; done",
            ]
        )
        return cmd

    def ensure_container(self, handle: WorkspaceHandle) -> str:
        """Start the ephemeral sandbox container for `handle` if not already running."""
        if handle.container_id:
            return handle.container_id

        if not self._preflight_done or not self._resolved_image_tag:
            self.preflight(repo_path=handle.worktree_path)

        assert self._resolved_image_tag is not None
        image_tag = self._resolved_image_tag
        container_name = (
            f"sf-sandbox-issue-{handle.issue_number}-{uuid.uuid4().hex[:8]}"
        )
        start_cmd = self._build_start_command(handle, image_tag, container_name)
        proc = subprocess.run(
            start_cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:600]
            raise EnvironmentToolchainError(
                f"Failed to start sandbox container ({self.runtime_binary} run, exit {proc.returncode}): {detail}"
            )
        container_id = (proc.stdout or "").strip().splitlines()[-1].strip() if proc.stdout.strip() else container_name
        handle.container_id = container_id
        handle.container_name = container_name
        handle.sandbox_backend = self.sandbox_config.backend
        handle.sandbox_image = image_tag
        logger.info(
            "Started sandbox container %s (%s, image=%s, issue=#%d)",
            container_name,
            self.sandbox_config.backend,
            image_tag,
            handle.issue_number,
        )
        return container_id

    def stop_container(self, handle: WorkspaceHandle) -> None:
        """Stop and remove the ephemeral container associated with `handle`."""
        target = handle.container_id or handle.container_name
        if not target:
            return
        try:
            self._run_runtime(["rm", "-f", target], timeout=30)
            logger.info("Removed sandbox container %s", handle.container_name or target)
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("Failed to remove sandbox container %s: %s", target, exc)
        finally:
            handle.container_id = None
            handle.container_name = None

    # ------------------------------------------------------------------
    # WorkspaceRunner Protocol Implementation
    # ------------------------------------------------------------------

    def prepare_issue_workspace(
        self,
        issue_number: int,
        branch_name: str,
        base_branch: str = "main",
        is_rework: bool = False,
    ) -> WorkspaceHandle:
        handle = self._git.prepare_issue_workspace(
            issue_number=issue_number,
            branch_name=branch_name,
            base_branch=base_branch,
            is_rework=is_rework,
        )
        handle.sandbox_backend = self.sandbox_config.backend
        try:
            self.ensure_container(handle)
        except Exception:
            self._git.cleanup_workspace(handle)
            raise
        return handle

    def prepare_review_workspace(
        self,
        issue_number: int,
        branch_name: str,
        base_branch: str = "main",
    ) -> WorkspaceHandle:
        handle = self._git.prepare_review_workspace(
            issue_number=issue_number,
            branch_name=branch_name,
            base_branch=base_branch,
        )
        handle.sandbox_backend = self.sandbox_config.backend
        try:
            self.ensure_container(handle)
        except Exception:
            self._git.cleanup_workspace(handle)
            raise
        return handle

    def run_command(
        self,
        handle: WorkspaceHandle,
        command: str,
        name: str = "shell",
        timeout_seconds: int = 120,
        *,
        wrap_xvfb: bool | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> CommandEvidence:
        validate_shell_command(command, handle.worktree_path)
        container_id = self.ensure_container(handle)

        use_xvfb = (
            wrap_xvfb
            if wrap_xvfb is not None
            else (self.sandbox_config.xvfb and should_wrap_xvfb(command, name))
        )

        exec_cmd: list[str] = [self.runtime_binary, "exec", "-w", "/workspace"]
        if extra_env:
            for k, v in extra_env.items():
                if not is_secret_env_var(k):
                    exec_cmd.extend(["-e", f"{k}={v}"])
        exec_cmd.append(container_id)

        if use_xvfb:
            exec_cmd.extend(
                [
                    "xvfb-run",
                    "-a",
                    "--server-args=-screen 0 1280x800x24",
                    "sh",
                    "-c",
                    _SHELL_EXEC_SHIM,
                    "--",
                    command,
                ]
            )
        else:
            exec_cmd.extend(["sh", "-c", _SHELL_EXEC_SHIM, "--", command])

        started = time.monotonic()
        proc = subprocess.Popen(
            exec_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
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
            with contextlib.suppress(OSError):
                proc.terminate()
            try:
                out, _err = proc.communicate(timeout=2)
                partial_stdout = out or ""
            except (subprocess.TimeoutExpired, OSError, ValueError):
                with contextlib.suppress(OSError):
                    proc.kill()
                partial_stdout = ""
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
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=2)

    def get_diff(self, handle: WorkspaceHandle, against_base: bool = True) -> str:
        return self._git.get_diff(handle, against_base=against_base)

    def get_changed_files(self, handle: WorkspaceHandle) -> list[str]:
        return self._git.get_changed_files(handle)

    def get_status(self, handle: WorkspaceHandle) -> str:
        return self._git.get_status(handle)

    def get_recent_commits(self, handle: WorkspaceHandle, limit: int = 10) -> str:
        return self._git.get_recent_commits(handle, limit=limit)

    def find_unresolved_conflicts(self, handle: WorkspaceHandle) -> list[str]:
        return self._git.find_unresolved_conflicts(handle)

    def commit_all(self, handle: WorkspaceHandle, message: str) -> bool:
        return self._git.commit_all(handle, message)

    def push_branch(self, handle: WorkspaceHandle) -> None:
        self._git.push_branch(handle)

    def cleanup_workspace(self, handle: WorkspaceHandle) -> None:
        try:
            self.stop_container(handle)
        finally:
            self._git.cleanup_workspace(handle)
