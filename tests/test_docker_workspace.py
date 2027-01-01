"""Unit tests for sandbox configuration ceilings and DockerWorkspaceRunner (no Docker daemon required)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from vibefab.config import (
    FactoryConfig,
    ResolvedSandboxConfig,
    SandboxConfig,
    SandboxServiceConfig,
    TargetRepoCommands,
    TargetRepoConfig,
    TargetRepoSandboxConfig,
    UIVerificationConfig,
    is_secret_env_var,
    parse_memory_to_bytes,
    resolve_sandbox_config,
)
from vibefab.models import GitHubIssue
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.roles.runner import run_developer
from vibefab.safety import CostBudgetTracker, EnvironmentToolchainError
from vibefab.workspace.base import WorkspaceHandle
from vibefab.workspace.docker_runner import (
    MANAGED_LABEL,
    DockerWorkspaceRunner,
    prune_orphaned_containers,
    prune_orphaned_networks,
    should_wrap_xvfb,
)
from vibefab.workspace.git_worktree import GitWorktreeRunner


def _completed(args: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# Sandbox config resolution & security ceilings
# ---------------------------------------------------------------------------


def test_sandbox_defaults_to_worktree_backward_compatible() -> None:
    cfg = FactoryConfig(target_repo="owner/repo")
    assert cfg.sandbox.backend == "worktree"
    resolved = resolve_sandbox_config(cfg.sandbox, None, stack="python")
    assert resolved.backend == "worktree"
    assert resolved.is_containerized is False
    assert resolved.xvfb is False
    assert resolved.ui_verification.enabled is False


def test_sandbox_preset_aliases_and_viewports() -> None:
    server = SandboxConfig(backend="docker", image="playwright")
    resolved = resolve_sandbox_config(server, None)
    assert resolved.image == "mcr.microsoft.com/playwright:v1.49.0-noble"

    ui_cfg = UIVerificationConfig.model_validate(
        {
            "enabled": True,
            "mode": "web",
            "always": True,
            "routes": ["dashboard", "/settings"],
            "viewports": ["1440x900", {"name": "mobile", "width": 390, "height": 844}],
        }
    )
    assert ui_cfg.trigger == "always"
    assert ui_cfg.routes == ["/dashboard", "/settings"]
    assert [(v.width, v.height) for v in ui_cfg.viewports] == [(1440, 900), (390, 844)]


def test_sandbox_server_security_ceilings_enforce_policy() -> None:
    server = SandboxConfig(
        backend="worktree",
        allowed_backends=["worktree"],
        allow_custom_dockerfile=False,
        max_cpus=2.0,
        max_memory="2g",
        max_pids_limit=256,
    )

    # Disallowed backend is rejected
    with pytest.raises(ValueError, match="not permitted by server policy"):
        resolve_sandbox_config(server, TargetRepoSandboxConfig(backend="docker"))

    # Disallowed custom Dockerfile is rejected
    server_docker = SandboxConfig(
        allowed_backends=["worktree", "docker"],
        allow_custom_dockerfile=False,
        max_cpus=2.0,
        max_memory="2g",
        max_pids_limit=256,
    )
    with pytest.raises(ValueError, match="allow_custom_dockerfile"):
        resolve_sandbox_config(
            server_docker,
            TargetRepoSandboxConfig(backend="docker", dockerfile=".factory/Dockerfile.sandbox"),
        )

    # Path traversal in Dockerfile is rejected
    with pytest.raises(ValueError, match="traverse outside repository"):
        TargetRepoSandboxConfig(dockerfile="../outside/Dockerfile")

    # CPU, memory, and PIDs above ceilings are clamped down
    server_allow_df = SandboxConfig(
        allowed_backends=["worktree", "docker"],
        allow_custom_dockerfile=True,
        max_cpus=2.0,
        max_memory="2g",
        max_pids_limit=256,
    )
    resolved = resolve_sandbox_config(
        server_allow_df,
        TargetRepoSandboxConfig(
            backend="docker",
            dockerfile=".factory/Dockerfile.sandbox",
            cpus=16.0,
            memory="32g",
            pids_limit=4096,
            env_passthrough=["RUST_LOG", "GITHUB_TOKEN", "LOCAL_AI_API_KEY", "SSH_AUTH_SOCK", "CI"],
        ),
    )
    assert resolved.cpus == 2.0
    assert resolved.memory == "2g"
    assert resolved.pids_limit == 256
    assert len(resolved.clamped_fields) == 3
    assert resolved.env_passthrough == ["RUST_LOG", "CI"]
    assert set(resolved.blocked_env_vars) == {"GITHUB_TOKEN", "LOCAL_AI_API_KEY", "SSH_AUTH_SOCK"}
    assert parse_memory_to_bytes("4g") == 4 * 1024**3
    assert is_secret_env_var("OPENAI_API_KEY") is True
    assert is_secret_env_var("RUST_BACKTRACE") is False


# ---------------------------------------------------------------------------
# DockerWorkspaceRunner lifecycle, hardening, mounts, xvfb, timeouts, GC
# ---------------------------------------------------------------------------


def _make_git_runner_stub(worktree_path: Path) -> MagicMock:
    git_stub = MagicMock(spec=GitWorktreeRunner)
    handle = WorkspaceHandle(
        issue_number=42,
        worktree_path=worktree_path,
        branch_name="factory/issue-42-demo",
        base_branch="main",
    )
    git_stub.prepare_issue_workspace.return_value = handle
    git_stub.prepare_review_workspace.return_value = handle
    git_stub.get_diff.return_value = "diff --git a/a.py b/a.py"
    git_stub.get_changed_files.return_value = ["a.py"]
    git_stub.get_status.return_value = " M a.py"
    git_stub.get_recent_commits.return_value = "abc1234 init"
    git_stub.find_unresolved_conflicts.return_value = []
    git_stub.commit_all.return_value = True
    return git_stub


def test_docker_runner_hardening_uid_mounts_no_secret_leak_and_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt = tmp_path / "wt-42"
    wt.mkdir()
    git_stub = _make_git_runner_stub(wt)

    resolved = ResolvedSandboxConfig(
        backend="docker",
        runtime_binary="docker",
        image="python:3.12-slim",
        network="none",
        xvfb=False,
        cpus=2.0,
        memory="4g",
        pids_limit=512,
        mount_caches=["cargo", "pip"],
        env_passthrough=["CI", "RUST_LOG", "GITHUB_TOKEN", "SSH_AUTH_SOCK"],
    )
    host_env = {
        "CI": "true",
        "RUST_LOG": "info",
        "GITHUB_TOKEN": "ghp_super_secret",
        "LOCAL_AI_API_KEY": "sk-secret",
        "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
    }

    run_calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        run_calls.append(cmd)
        if cmd[1:3] == ["info", "--format"]:
            return _completed(cmd, 0, stdout="27.3.1\n")
        if cmd[1:3] == ["image", "inspect"]:
            return _completed(cmd, 0, stdout="[]")
        if cmd[1:3] == ["volume", "inspect"]:
            return _completed(cmd, 0, stdout="[]")
        if cmd[1] == "run" and "-d" in cmd:
            return _completed(cmd, 0, stdout="cid-1234567890ab\n")
        if cmd[1:3] == ["rm", "-f"]:
            return _completed(cmd, 0, stdout="cid-1234567890ab\n")
        return _completed(cmd, 0)

    monkeypatch.setattr("shutil.which", lambda binary: f"/usr/bin/{binary}")
    monkeypatch.setattr("subprocess.run", fake_run)

    runner = DockerWorkspaceRunner(
        git_runner=git_stub,
        sandbox_config=resolved,
        repo_slug="owner/repo",
        run_id="run-42",
        host_env=host_env,
    )

    handle = runner.prepare_issue_workspace(42, "factory/issue-42-demo")
    assert handle.container_id == "cid-1234567890ab"
    assert handle.sandbox_backend == "docker"

    start_cmd = next(c for c in run_calls if c[1] == "run" and "-d" in c)
    assert "--init" in start_cmd
    assert "--cap-drop=ALL" in start_cmd
    assert "--security-opt=no-new-privileges" in start_cmd
    assert "--cpus" in start_cmd and "2.0" in start_cmd
    assert "--memory" in start_cmd and "4g" in start_cmd
    assert "--pids-limit" in start_cmd and "512" in start_cmd
    assert "--network" in start_cmd and "none" in start_cmd
    assert MANAGED_LABEL in start_cmd
    assert "vibefab.issue=42" in start_cmd
    assert f"{wt.resolve()}:/workspace" in start_cmd
    assert "--user" in start_cmd

    # Cache volumes mounted + env vars set
    assert any(":/cache/cargo" in arg for arg in start_cmd)
    assert "CARGO_HOME=/cache/cargo" in start_cmd
    assert any(":/cache/pip" in arg for arg in start_cmd)
    assert "PIP_CACHE_DIR=/cache/pip" in start_cmd

    # Safe env vars forwarded; secrets & SSH NEVER present
    joined = " ".join(start_cmd)
    assert "CI=true" in start_cmd
    assert "RUST_LOG=info" in start_cmd
    assert "ghp_super_secret" not in joined
    assert "GITHUB_TOKEN" not in joined
    assert "LOCAL_AI_API_KEY" not in joined
    assert "SSH_AUTH_SOCK" not in joined
    assert ".ssh" not in joined

    # Git operations delegate directly to host GitWorktreeRunner
    assert runner.get_diff(handle) == "diff --git a/a.py b/a.py"
    assert runner.get_changed_files(handle) == ["a.py"]
    assert runner.commit_all(handle, "feat: x") is True
    runner.push_branch(handle)
    git_stub.push_branch.assert_called_once_with(handle)

    # Cleanup stops/removes container AND cleans up host worktree
    runner.cleanup_workspace(handle)
    assert handle.container_id is None
    assert any(c[:3] == ["docker", "rm", "-f"] and "cid-1234567890ab" in c for c in run_calls)
    git_stub.cleanup_workspace.assert_called_once_with(handle)


def test_podman_backend_rootless_info_and_user_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt = tmp_path / "wt-pod"
    wt.mkdir()
    git_stub = _make_git_runner_stub(wt)
    resolved = ResolvedSandboxConfig(
        backend="podman",
        runtime_binary="podman",
        image="node:22-bookworm",
    )
    run_calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        run_calls.append(cmd)
        if cmd[1:3] == ["info", "--format"]:
            return _completed(cmd, 0, stdout="5.7.0 true\n")
        if cmd[1] == "run" and "-d" in cmd:
            return _completed(cmd, 0, stdout="pod-cid-1\n")
        return _completed(cmd, 0, stdout="ok")

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr("subprocess.run", fake_run)

    runner = DockerWorkspaceRunner(git_runner=git_stub, sandbox_config=resolved, repo_slug="a/b")
    handle = runner.prepare_issue_workspace(7, "factory/issue-7")

    info_cmd = next(c for c in run_calls if c[1] == "info")
    assert "{{.Version.Version}}" in info_cmd[-1]
    assert "{{.ServerVersion}}" not in info_cmd[-1]

    start_cmd = next(c for c in run_calls if c[1] == "run" and "-d" in c)
    assert start_cmd[0] == "podman"
    assert "--userns=keep-id" not in start_cmd
    user_idx = start_cmd.index("--user")
    assert start_cmd[user_idx + 1] == "0:0"
    assert "--cap-drop=ALL" in start_cmd
    assert "--security-opt=no-new-privileges" in start_cmd
    runner.cleanup_workspace(handle)


def test_podman_backend_rootful_uses_host_uid_gid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt = tmp_path / "wt-pod-rootful"
    wt.mkdir()
    git_stub = _make_git_runner_stub(wt)
    resolved = ResolvedSandboxConfig(
        backend="podman",
        runtime_binary="podman",
        image="node:22-bookworm",
    )
    run_calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        run_calls.append(cmd)
        if cmd[1:3] == ["info", "--format"]:
            return _completed(cmd, 0, stdout="5.7.0 false\n")
        if cmd[1] == "run" and "-d" in cmd:
            return _completed(cmd, 0, stdout="pod-cid-2\n")
        return _completed(cmd, 0, stdout="ok")

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr(
        "vibefab.workspace.docker_runner._host_uid_gid",
        lambda: (1000, 1000),
    )

    runner = DockerWorkspaceRunner(git_runner=git_stub, sandbox_config=resolved, repo_slug="a/b")
    handle = runner.prepare_issue_workspace(8, "factory/issue-8")
    start_cmd = next(c for c in run_calls if c[1] == "run" and "-d" in c)
    assert "--userns=keep-id" not in start_cmd
    user_idx = start_cmd.index("--user")
    assert start_cmd[user_idx + 1] == "1000:1000"
    runner.cleanup_workspace(handle)


def test_docker_runner_xvfb_wrapping_and_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt = tmp_path / "wt-xvfb"
    wt.mkdir()
    git_stub = _make_git_runner_stub(wt)
    resolved = ResolvedSandboxConfig(
        backend="docker",
        runtime_binary="docker",
        image="custom:xvfb",
        xvfb=True,
    )

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "run" and "-d" in cmd:
            return _completed(cmd, 0, stdout="cid-xvfb\n")
        return _completed(cmd, 0, stdout="/usr/bin/xvfb-run\n")

    exec_invocations: list[list[str]] = []

    class FakePopen:
        def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
            exec_invocations.append(cmd)
            self.cmd = cmd
            self.returncode = 0
            self._killed = False

        def communicate(self, timeout: int | None = None) -> tuple[str, str]:
            if "sleep_forever" in self.cmd[-1] and not self._killed:
                self._killed = True
                raise subprocess.TimeoutExpired(cmd=self.cmd, timeout=timeout or 1)
            return ("ok-output", "")

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: int | None = None) -> int:
            return self.returncode

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("subprocess.Popen", FakePopen)

    runner = DockerWorkspaceRunner(git_runner=git_stub, sandbox_config=resolved)
    handle = runner.prepare_issue_workspace(42, "factory/issue-42")

    # Test step -> wrapped with xvfb-run -a
    ev_test = runner.run_command(handle, "cargo test --workspace", name="test", timeout_seconds=30)
    assert ev_test.passed is True
    assert "xvfb-run" in exec_invocations[-1]
    assert "-a" in exec_invocations[-1]

    # Lint step -> not wrapped with xvfb-run
    ev_lint = runner.run_command(handle, "cargo fmt --all -- --check", name="lint", timeout_seconds=30)
    assert ev_lint.passed is True
    assert "xvfb-run" not in exec_invocations[-1]

    # Timeout returns exit 124
    ev_timeout = runner.run_command(handle, "echo sleep_forever", name="test", timeout_seconds=1)
    assert ev_timeout.exit_code == 124
    assert "timed out" in ev_timeout.stderr.lower()

    assert should_wrap_xvfb("xvfb-run -a pytest", "test") is False
    assert should_wrap_xvfb("cargo test", "shell") is True
    assert should_wrap_xvfb("cargo fmt --check", "lint") is False


def test_docker_preflight_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wt = tmp_path / "wt-pf"
    wt.mkdir()
    git_stub = _make_git_runner_stub(wt)

    # 1. Missing docker binary
    monkeypatch.setattr("shutil.which", lambda _b: None)
    runner = DockerWorkspaceRunner(
        git_runner=git_stub,
        sandbox_config=ResolvedSandboxConfig(backend="docker", image="python:3.12-slim"),
    )
    with pytest.raises(EnvironmentToolchainError, match="not found on PATH"):
        runner.preflight(repo_path=wt)

    # 2. Daemon unreachable
    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr(
        "subprocess.run",
        lambda cmd, **_kw: _completed(cmd, 1, stderr="Cannot connect to the Docker daemon"),
    )
    with pytest.raises(EnvironmentToolchainError, match="not reachable"):
        runner.preflight(repo_path=wt)

    # 3. Missing xvfb-run inside image when xvfb=True
    def fake_no_xvfb(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["info", "--format"]:
            return _completed(cmd, 0, stdout="27.3.1\n")
        if cmd[1:3] == ["image", "inspect"]:
            return _completed(cmd, 0, stdout="[]")
        if "command -v xvfb-run" in cmd:
            return _completed(cmd, 1, stderr="")
        return _completed(cmd, 0)

    monkeypatch.setattr("subprocess.run", fake_no_xvfb)
    runner_xvfb = DockerWorkspaceRunner(
        git_runner=git_stub,
        sandbox_config=ResolvedSandboxConfig(
            backend="docker", image="python:3.12-slim", xvfb=True
        ),
    )
    with pytest.raises(EnvironmentToolchainError, match="xvfb-run"):
        runner_xvfb.preflight(repo_path=wt)

    # 4. Custom Dockerfile build triggered when image missing
    df_dir = wt / ".factory"
    df_dir.mkdir()
    (df_dir / "Dockerfile.sandbox").write_text("FROM alpine:3.20\n", encoding="utf-8")
    built_cmds: list[list[str]] = []

    def fake_build(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        built_cmds.append(cmd)
        if cmd[1:3] == ["image", "inspect"]:
            return _completed(cmd, 1, stderr="No such image")
        return _completed(cmd, 0, stdout="ok")

    monkeypatch.setattr("subprocess.run", fake_build)
    runner_df = DockerWorkspaceRunner(
        git_runner=git_stub,
        sandbox_config=ResolvedSandboxConfig(
            backend="docker", dockerfile=".factory/Dockerfile.sandbox"
        ),
        repo_slug="zmad5306/VeilAITest",
    )
    info = runner_df.preflight(repo_path=wt)
    assert info["built"] is True
    assert info["image"].startswith("vibefab-sandbox-zmad5306-veilaitest:")
    assert any(c[1] == "build" for c in built_cmds)


def test_prune_orphaned_containers_filters_keep_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[1] == "ps":
            return _completed(cmd, 0, stdout="cid-keep-1\ncid-orphan-2\ncid-orphan-3\n")
        return _completed(cmd, 0)

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr("subprocess.run", fake_run)

    removed = prune_orphaned_containers("docker", keep_container_ids={"cid-keep-1"})
    assert removed == ["cid-orphan-2", "cid-orphan-3"]
    assert any(
        c[:3] == ["docker", "rm", "-f"] and "cid-orphan-2" in c and "cid-keep-1" not in c
        for c in calls
    )


def test_orchestrator_selects_docker_workspace_runner(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        target_repo="owner/app",
        state_dir=tmp_path / "state",
        sandbox=SandboxConfig(
            backend="worktree",
            allowed_backends=["worktree", "docker"],
            allow_custom_dockerfile=True,
        ),
    )
    orch = FactoryOrchestrator(cfg, github=MagicMock())
    handle = WorkspaceHandle(
        issue_number=5,
        worktree_path=tmp_path / "wt",
        branch_name="factory/issue-5",
        base_branch="main",
    )

    # Repo requests Docker -> orchestrator wraps GitWorktreeRunner in DockerWorkspaceRunner
    repo_docker = TargetRepoConfig(
        stack="rust",
        sandbox=TargetRepoSandboxConfig(backend="docker", image="rust-desktop"),
    )
    active_ws, resolved = orch._resolve_workspace_for_run(handle, repo_docker, run_id="r1")
    assert isinstance(active_ws, DockerWorkspaceRunner)
    assert resolved.backend == "docker"
    assert handle.sandbox_backend == "docker"

    # Repo without sandbox override -> stays on GitWorktreeRunner
    repo_default = TargetRepoConfig(stack="python")
    active_ws2, resolved2 = orch._resolve_workspace_for_run(handle, repo_default, run_id="r2")
    assert isinstance(active_ws2, GitWorktreeRunner)
    assert resolved2.backend == "worktree"


def test_run_developer_skips_host_preflight_when_containerized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt = tmp_path / "wt-dev"
    wt.mkdir()
    handle = WorkspaceHandle(
        issue_number=9,
        worktree_path=wt,
        branch_name="factory/issue-9",
        base_branch="main",
        sandbox_backend="docker",
    )

    class ContainerStub:
        is_containerized = True

        def __init__(self) -> None:
            self.preflight_called = False

        def preflight(self, repo_path: Path | None = None) -> dict[str, Any]:
            self.preflight_called = True
            raise EnvironmentToolchainError("Simulated container preflight failure")

    # Even if a nonexistent compiler is configured, host check_toolchain_preflight must NOT run!
    def _fail_if_host_preflight_called(*_a: Any, **_kw: Any) -> list[str]:
        raise AssertionError("Host check_toolchain_preflight should be skipped for containers")

    monkeypatch.setattr(
        "vibefab.roles.runner.check_toolchain_preflight",
        _fail_if_host_preflight_called,
    )
    stub = ContainerStub()
    cfg = FactoryConfig(target_repo="owner/app", state_dir=tmp_path / "state")
    target = TargetRepoConfig(
        stack="rust",
        commands=TargetRepoCommands(test="nonexistent-host-cargo-binary test"),
    )
    with pytest.raises(EnvironmentToolchainError, match="Simulated container preflight failure"):
        run_developer(
            gateway=MagicMock(),
            config=cfg,
            workspace=stub,  # type: ignore[arg-type]
            handle=handle,
            target_config=target,
            issue=GitHubIssue(number=9, title="Test"),
            po_output=None,
            architect_output=MagicMock(model_dump=lambda: {}),
            conflict_info=None,
            rework_feedback="",
            rework_cycle=0,
            budget=CostBudgetTracker(cfg.guardrails),
        )
    assert stub.preflight_called is True


# ---------------------------------------------------------------------------
# Sidecar Service Containers (Docker & Podman)
# ---------------------------------------------------------------------------


def test_sandbox_service_config_parsing_and_validation() -> None:
    svc = SandboxServiceConfig(
        image="postgres:16-alpine",
        env={"POSTGRES_USER": "postgres", "POSTGRES_PASSWORD": "test"},
        ports=[5432, 5432],
        cmd=["-c", "log_statement=all"],
        healthcheck_cmd=["pg_isready", "-U", "postgres"],
        startup_timeout_seconds=25,
        expose_env={"DATABASE_URL": "postgres://postgres:test@postgres:5432/test"},
    )
    assert svc.image == "postgres:16-alpine"
    assert svc.ports == [5432]

    # Invalid image / port / env / service name rejected fail-closed
    with pytest.raises(ValueError, match="Invalid sandbox service image"):
        SandboxServiceConfig(image="bad image with spaces")
    with pytest.raises(ValueError, match="Invalid sandbox service port"):
        SandboxServiceConfig(image="minio/minio", ports=[70000])
    with pytest.raises(ValueError, match="Invalid environment variable name"):
        SandboxServiceConfig(image="minio/minio", expose_env={"9BAD": "x"})
    with pytest.raises(ValueError, match="control characters"):
        SandboxServiceConfig(image="minio/minio", expose_env={"S3_ENDPOINT": "http://minio\n9000"})
    with pytest.raises(ValueError, match="Invalid sandbox service name"):
        TargetRepoSandboxConfig(
            backend="docker",
            services={"bad service!": SandboxServiceConfig(image="postgres:16-alpine")},
        )

    # Repo services override server defaults and active_service_names reflects backend
    server = SandboxConfig(
        backend="docker",
        allowed_backends=["worktree", "docker", "podman"],
    )
    repo_sandbox = TargetRepoSandboxConfig(
        backend="docker",
        image="python",
        services={
            "postgres": svc,
            "minio": SandboxServiceConfig(
                image="minio/minio:latest",
                ports=[9000],
                cmd=["server", "/data"],
                expose_env={"S3_ENDPOINT": "http://minio:9000"},
            ),
        },
    )
    resolved = resolve_sandbox_config(server, repo_sandbox)
    assert resolved.active_service_names == ["postgres", "minio"]
    assert resolved.services["minio"].expose_env["S3_ENDPOINT"] == "http://minio:9000"

    worktree_resolved = resolve_sandbox_config(
        SandboxConfig(backend="worktree"),
        TargetRepoSandboxConfig(services={"postgres": svc}),
    )
    assert worktree_resolved.active_service_names == []


@pytest.mark.parametrize("backend", ["docker", "podman"])
def test_sidecar_services_internal_network_env_injection_and_cleanup(
    backend: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt = tmp_path / f"wt-{backend}"
    wt.mkdir()
    git_stub = _make_git_runner_stub(wt)
    resolved = ResolvedSandboxConfig(
        backend=backend,  # type: ignore[arg-type]
        runtime_binary=backend,
        image="python:3.12-slim",
        network="none",
        services={
            "postgres": SandboxServiceConfig(
                image="postgres:16-alpine",
                env={"POSTGRES_PASSWORD": "test"},
                ports=[5432],
                healthcheck_cmd=["pg_isready", "-U", "postgres"],
                startup_timeout_seconds=10,
                expose_env={"DATABASE_URL": "postgres://postgres:test@postgres:5432/test"},
            ),
            "minio": SandboxServiceConfig(
                image="minio/minio:latest",
                cmd=["server", "/data", "--address", ":9000"],
                ports=[9000],
                startup_timeout_seconds=10,
                expose_env={"S3_ENDPOINT": "http://minio:9000"},
            ),
        },
    )

    calls: list[list[str]] = []
    run_counter = {"n": 0}
    hc_attempts = {"pg": 0}

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[1:3] == ["info", "--format"]:
            return _completed(cmd, 0, stdout="5.7.0 true\n" if backend == "podman" else "27.3.1\n")
        if cmd[1:3] == ["image", "inspect"]:
            return _completed(cmd, 0, stdout="[]")
        if cmd[1:3] == ["network", "create"]:
            return _completed(cmd, 0, stdout="net-id-1\n")
        if cmd[1] == "run" and "-d" in cmd:
            run_counter["n"] += 1
            return _completed(cmd, 0, stdout=f"cid-{run_counter['n']}\n")
        if cmd[1] == "exec" and "pg_isready" in cmd:
            hc_attempts["pg"] += 1
            # Succeed on 2nd poll to exercise readiness retry loop
            return _completed(cmd, 0 if hc_attempts["pg"] >= 2 else 1)
        if cmd[1] == "inspect" and "{{.State.Running}}" in cmd:
            return _completed(cmd, 0, stdout="true\n")
        return _completed(cmd, 0, stdout="ok\n")

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr("subprocess.run", fake_run)

    runner = DockerWorkspaceRunner(
        git_runner=git_stub,
        sandbox_config=resolved,
        repo_slug="owner/repo",
        run_id="run-42",
    )
    runner._readiness_poll_interval = 0.001

    handle = runner.prepare_issue_workspace(42, "factory/issue-42")
    assert handle.sandbox_network is not None
    assert handle.sandbox_network.startswith("vibefab-net-")
    assert handle.service_container_ids == ["cid-1", "cid-2"]
    assert handle.container_id == "cid-3"
    assert handle.sandbox_services == ["postgres", "minio"]

    # Internal bridge network created with `--internal` (zero outbound internet)
    net_create = next(c for c in calls if c[1:3] == ["network", "create"])
    assert net_create[0] == backend
    assert "--internal" in net_create
    assert handle.sandbox_network in net_create

    # Sidecars attached to ephemeral internal network with DNS aliases
    run_cmds = [c for c in calls if c[1] == "run" and "-d" in c]
    assert len(run_cmds) == 3
    pg_cmd, minio_cmd, main_cmd = run_cmds
    assert "--network" in pg_cmd and handle.sandbox_network in pg_cmd
    assert "--network-alias" in pg_cmd and "postgres" in pg_cmd
    assert "POSTGRES_PASSWORD=test" in pg_cmd
    assert any(arg.startswith("vibefab-svc-postgres-") for arg in pg_cmd)

    assert "--network-alias" in minio_cmd and "minio" in minio_cmd
    assert minio_cmd[-3:] == ["server", "/data", "--address"] or minio_cmd[-4:] == [
        "server",
        "/data",
        "--address",
        ":9000",
    ]
    assert any(c[1] == "exec" and "9000" in c[-1] for c in calls)

    # Main container attaches to internal network (NOT bridge/internet) and gets expose_env
    net_idx = main_cmd.index("--network")
    assert main_cmd[net_idx + 1] == handle.sandbox_network
    assert "DATABASE_URL=postgres://postgres:test@postgres:5432/test" in main_cmd
    assert "S3_ENDPOINT=http://minio:9000" in main_cmd

    # Cleanup deterministically removes main container, sidecars, AND ephemeral network
    saved_net = handle.sandbox_network
    runner.cleanup_workspace(handle)
    assert handle.container_id is None
    assert handle.service_container_ids == []
    assert handle.sandbox_network is None
    assert any(c[:3] == [backend, "rm", "-f"] and "cid-3" in c for c in calls)
    assert any(c[:3] == [backend, "rm", "-f"] and "cid-1" in c and "cid-2" in c for c in calls)
    assert any(c == [backend, "network", "rm", saved_net] for c in calls)


def test_sidecar_readiness_failure_triggers_guaranteed_teardown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt = tmp_path / "wt-fail"
    wt.mkdir()
    git_stub = _make_git_runner_stub(wt)
    resolved = ResolvedSandboxConfig(
        backend="docker",
        runtime_binary="docker",
        image="python:3.12-slim",
        services={
            "postgres": SandboxServiceConfig(
                image="postgres:16-alpine",
                healthcheck_cmd=["pg_isready"],
                startup_timeout_seconds=1,
            ),
            "broken": SandboxServiceConfig(
                image="minio/minio:latest",
                healthcheck_cmd=["false"],
                startup_timeout_seconds=1,
            ),
        },
    )

    calls: list[list[str]] = []
    run_n = {"n": 0}

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[1:3] == ["info", "--format"]:
            return _completed(cmd, 0, stdout="27.3.1\n")
        if cmd[1:3] == ["image", "inspect"]:
            return _completed(cmd, 0, stdout="[]")
        if cmd[1:3] == ["network", "create"]:
            return _completed(cmd, 0, stdout="net-fail\n")
        if cmd[1] == "run" and "-d" in cmd:
            run_n["n"] += 1
            return _completed(cmd, 0, stdout=f"svc-cid-{run_n['n']}\n")
        if cmd[1] == "exec" and "pg_isready" in cmd:
            return _completed(cmd, 0)
        if cmd[1] == "exec" and "false" in cmd:
            return _completed(cmd, 1, stderr="not ready")
        if cmd[1] == "inspect" and "{{.State.Running}}" in cmd:
            return _completed(cmd, 0, stdout="false\n")
        if cmd[1] == "logs":
            return _completed(cmd, 0, stderr="crash boom")
        return _completed(cmd, 0)

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr("subprocess.run", fake_run)

    runner = DockerWorkspaceRunner(
        git_runner=git_stub,
        sandbox_config=resolved,
        repo_slug="owner/repo",
        run_id="run-crash",
    )
    runner._readiness_poll_interval = 0.001

    with pytest.raises(EnvironmentToolchainError, match="exited before becoming ready"):
        runner.prepare_issue_workspace(99, "factory/issue-99")

    # Both started sidecars and ephemeral network MUST be cleaned up even on failure
    assert any(
        c[:3] == ["docker", "rm", "-f"] and "svc-cid-1" in c and "svc-cid-2" in c for c in calls
    )
    assert any(c[:3] == ["docker", "network", "rm"] and c[3].startswith("vibefab-net-") for c in calls)
    git_stub.cleanup_workspace.assert_called_once()


def test_prune_orphaned_containers_and_networks_cleans_stale_sidecars_and_nets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[1] == "ps":
            if "name=vibefab-svc-" in cmd:
                return _completed(cmd, 0, stdout="svc-orphan-9\n")
            return _completed(cmd, 0, stdout="cid-orphan-1\n")
        if cmd[1:3] == ["network", "ls"]:
            return _completed(
                cmd,
                0,
                stdout="bridge\nhost\nvibefab-net-old-1\nvibefab-net-keep-2\n",
            )
        return _completed(cmd, 0)

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr("subprocess.run", fake_run)

    removed_containers = prune_orphaned_containers(
        "podman",
        keep_network_names={"vibefab-net-keep-2"},
    )
    assert removed_containers == ["cid-orphan-1", "svc-orphan-9"]
    assert any(c == ["podman", "network", "rm", "vibefab-net-old-1"] for c in calls)
    assert not any(c == ["podman", "network", "rm", "vibefab-net-keep-2"] for c in calls)
    assert not any(c == ["podman", "network", "rm", "bridge"] for c in calls)

    # Direct prune_orphaned_networks returns removed network list
    removed_nets = prune_orphaned_networks("podman", keep_network_names={"vibefab-net-keep-2"})
    assert removed_nets == ["vibefab-net-old-1"]


@pytest.mark.parametrize("configured_network,expect_connect", [("bridge", True), ("none", False)])
def test_dual_network_sidecars_attaches_configured_network_to_main_container_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured_network: str,
    expect_connect: bool,
) -> None:
    """When sandbox.network='bridge' and sidecars are configured, attach the main container
    to BOTH the internal sidecar network and `bridge` while keeping sidecars `--internal` only."""
    wt = tmp_path / f"wt-dual-{configured_network}"
    wt.mkdir()
    git_stub = _make_git_runner_stub(wt)
    resolved = ResolvedSandboxConfig(
        backend="docker",
        runtime_binary="docker",
        image="rust:1.85-slim",
        network=configured_network,
        services={
            "postgres": SandboxServiceConfig(
                image="postgres:16-alpine",
                ports=[5432],
                healthcheck_cmd=["pg_isready", "-U", "veil"],
                startup_timeout_seconds=10,
                expose_env={"DATABASE_URL": "postgres://veil:veil@postgres:5432/veil_test"},
            ),
        },
    )

    calls: list[list[str]] = []
    run_n = {"n": 0}

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[1:3] == ["info", "--format"]:
            return _completed(cmd, 0, stdout="27.3.1\n")
        if cmd[1:3] == ["image", "inspect"]:
            return _completed(cmd, 0, stdout="[]")
        if cmd[1:3] == ["network", "create"]:
            return _completed(cmd, 0, stdout="net-id\n")
        if cmd[1] == "run" and "-d" in cmd:
            run_n["n"] += 1
            return _completed(cmd, 0, stdout=f"cid-{run_n['n']}\n")
        if cmd[1] == "exec" and "pg_isready" in cmd:
            return _completed(cmd, 0)
        return _completed(cmd, 0)

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr("subprocess.run", fake_run)

    runner = DockerWorkspaceRunner(
        git_runner=git_stub,
        sandbox_config=resolved,
        repo_slug="owner/repo",
        run_id="run-dual",
    )
    runner._readiness_poll_interval = 0.001

    handle = runner.prepare_issue_workspace(47, "factory/issue-47")
    assert handle.service_container_ids == ["cid-1"]
    assert handle.container_id == "cid-2"
    assert handle.sandbox_network is not None

    connect_calls = [c for c in calls if c[1:3] == ["network", "connect"]]
    if expect_connect:
        assert connect_calls == [["docker", "network", "connect", "bridge", "cid-2"]]
    else:
        assert connect_calls == []


def test_dual_network_connect_failure_cleans_up_container_and_sidecars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If `docker network connect` fails, main container, sidecars, and internal network are torn down."""
    wt = tmp_path / "wt-dual-fail"
    wt.mkdir()
    git_stub = _make_git_runner_stub(wt)
    resolved = ResolvedSandboxConfig(
        backend="docker",
        runtime_binary="docker",
        image="rust:1.85-slim",
        network="bridge",
        services={
            "postgres": SandboxServiceConfig(
                image="postgres:16-alpine",
                ports=[5432],
                healthcheck_cmd=["pg_isready"],
                startup_timeout_seconds=10,
            ),
        },
    )

    calls: list[list[str]] = []
    run_n = {"n": 0}

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[1:3] == ["info", "--format"]:
            return _completed(cmd, 0, stdout="27.3.1\n")
        if cmd[1:3] == ["image", "inspect"]:
            return _completed(cmd, 0, stdout="[]")
        if cmd[1:3] == ["network", "create"]:
            return _completed(cmd, 0, stdout="net-id\n")
        if cmd[1] == "run" and "-d" in cmd:
            run_n["n"] += 1
            return _completed(cmd, 0, stdout=f"cid-{run_n['n']}\n")
        if cmd[1] == "exec" and "pg_isready" in cmd:
            return _completed(cmd, 0)
        if cmd[1:3] == ["network", "connect"]:
            return _completed(cmd, 1, stderr="network bridge not found")
        return _completed(cmd, 0)

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr("subprocess.run", fake_run)

    runner = DockerWorkspaceRunner(
        git_runner=git_stub,
        sandbox_config=resolved,
        repo_slug="owner/repo",
        run_id="run-dual-fail",
    )
    runner._readiness_poll_interval = 0.001

    with pytest.raises(EnvironmentToolchainError, match="Failed to attach sandbox container"):
        runner.prepare_issue_workspace(47, "factory/issue-47")

    assert any(c[:3] == ["docker", "rm", "-f"] and "cid-2" in c for c in calls)
    assert any(c[:3] == ["docker", "rm", "-f"] and "cid-1" in c for c in calls)
    assert any(c[:3] == ["docker", "network", "rm"] for c in calls)
    git_stub.cleanup_workspace.assert_called_once()


def test_is_container_exec_exhausted_detection() -> None:
    from vibefab.workspace.docker_runner import is_container_exec_exhausted

    assert is_container_exec_exhausted(
        128,
        "OCI runtime exec failed: exec failed: unable to start container process: "
        "nsexec-1: unable to spawn stage-2: Resource temporarily unavailable",
    )
    assert is_container_exec_exhausted(
        125,
        "Error response from daemon: Container abc123 is not running",
    )
    assert not is_container_exec_exhausted(101, "error[E0433]: failed to resolve")
    assert not is_container_exec_exhausted(0, "")


def test_recycle_container_preserves_sidecars_and_recovers_from_pid_exhaustion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `docker exec` hits exit 128 (`Resource temporarily unavailable`), run_command
    must recycle ONLY the main sandbox container (preserving sidecars + internal network)
    and retry the command once."""
    wt = tmp_path / "wt-recycle"
    wt.mkdir()
    git_stub = _make_git_runner_stub(wt)
    resolved = ResolvedSandboxConfig(
        backend="docker",
        runtime_binary="docker",
        image="rust:1.85-slim",
        network="bridge",
        services={
            "postgres": SandboxServiceConfig(
                image="postgres:16-alpine",
                ports=[5432],
                healthcheck_cmd=["pg_isready"],
                startup_timeout_seconds=10,
                expose_env={"DATABASE_URL": "postgres://postgres:test@postgres:5432/test"},
            ),
        },
    )

    calls: list[list[str]] = []
    run_n = {"n": 0}

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[1:3] == ["info", "--format"]:
            return _completed(cmd, 0, stdout="27.3.1\n")
        if cmd[1:3] == ["image", "inspect"]:
            return _completed(cmd, 0, stdout="[]")
        if cmd[1:3] == ["network", "create"]:
            return _completed(cmd, 0, stdout="net-id\n")
        if cmd[1] == "run" and "-d" in cmd:
            run_n["n"] += 1
            return _completed(cmd, 0, stdout=f"cid-{run_n['n']}\n")
        if cmd[1] == "exec" and "pg_isready" in cmd:
            return _completed(cmd, 0)
        return _completed(cmd, 0)

    exec_calls: list[list[str]] = []

    class _FakePopen:
        def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
            exec_calls.append(cmd)
            self._idx = len(exec_calls)
            self.returncode = 128 if self._idx == 1 else 0

        def communicate(self, timeout: int | None = None) -> tuple[str, str]:
            del timeout
            if self._idx == 1:
                return (
                    "",
                    "OCI runtime exec failed: unable to start container process: "
                    "unable to spawn stage-2: Resource temporarily unavailable",
                )
            return ("tests ok\n", "")

        def poll(self) -> int:
            return self.returncode

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    runner = DockerWorkspaceRunner(
        git_runner=git_stub,
        sandbox_config=resolved,
        repo_slug="owner/repo",
        run_id="run-recycle",
    )
    runner._readiness_poll_interval = 0.001

    handle = runner.prepare_issue_workspace(83, "factory/issue-83")
    assert handle.service_container_ids == ["cid-1"]
    assert handle.container_id == "cid-2"
    orig_net = handle.sandbox_network

    ev = runner.run_command(handle, "cargo test -p veil-sandbox", name="test")
    assert ev.exit_code == 0
    assert "tests ok" in ev.stdout
    assert len(exec_calls) == 2
    assert "cid-2" in exec_calls[0]
    assert "cid-3" in exec_calls[1]
    # Main container recycled to cid-3 while sidecar cid-1 and internal network stayed alive!
    assert handle.container_id == "cid-3"
    assert handle.service_container_ids == ["cid-1"]
    assert handle.sandbox_network == orig_net
    assert any(c == ["docker", "rm", "-f", "cid-2"] for c in calls)
    assert not any(c[:3] == ["docker", "rm", "-f"] and "cid-1" in c for c in calls)


def test_run_command_recycles_container_on_timeout_and_repeated_pid_exhaustion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timeout or repeated PID exhaustion (a fork-bombing command) must recycle the
    container so subsequent commands start clean, and append a clear sandbox hint."""
    wt = tmp_path / "wt-bomb"
    wt.mkdir()
    git_stub = _make_git_runner_stub(wt)
    resolved = ResolvedSandboxConfig(
        backend="docker",
        runtime_binary="docker",
        image="rust:1.85-slim",
        network="none",
    )

    run_n = {"n": 0}

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["info", "--format"]:
            return _completed(cmd, 0, stdout="27.3.1\n")
        if cmd[1:3] == ["image", "inspect"]:
            return _completed(cmd, 0, stdout="[]")
        if cmd[1] == "run" and "-d" in cmd:
            run_n["n"] += 1
            return _completed(cmd, 0, stdout=f"cid-{run_n['n']}\n")
        return _completed(cmd, 0)

    mode = {"step": "timeout"}

    class _FakePopen:
        def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
            self.cmd = cmd
            self.returncode: int | None = 128

        def communicate(self, timeout: int | None = None) -> tuple[str, str]:
            if mode["step"] == "timeout":
                raise subprocess.TimeoutExpired(self.cmd, timeout or 1)
            return (
                "",
                "OCI runtime exec failed: unable to spawn stage-2: Resource temporarily unavailable",
            )

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: int | None = None) -> int:
            del timeout
            return 0

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    runner = DockerWorkspaceRunner(
        git_runner=git_stub,
        sandbox_config=resolved,
        repo_slug="owner/repo",
        run_id="run-bomb",
    )
    handle = runner.prepare_issue_workspace(83, "factory/issue-83")
    assert handle.container_id == "cid-1"

    # 1. Timeout recycles cid-1 -> cid-2
    ev_to = runner.run_command(handle, "cargo test", name="test", timeout_seconds=1)
    assert ev_to.exit_code == 124
    assert handle.container_id == "cid-2"

    # 2. Repeated PID exhaustion recycles cid-2 -> cid-3 (retry) -> cid-4 (clean post-failure)
    mode["step"] = "exhaust"
    ev_ex = runner.run_command(handle, "cargo test", name="test")
    assert ev_ex.exit_code == 128
    assert "[VibeFab Sandbox] Container PID/exec limit exhausted" in ev_ex.stderr
    assert handle.container_id == "cid-4"


