"""CLI tests for `factory sandbox check` and `factory sandbox smoke` (mocked Docker, no daemon required)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from software_factory.cli import app
from software_factory.models import CommandEvidence
from software_factory.workspace.base import WorkspaceHandle

runner = CliRunner()

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _init_local_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    (repo_dir / ".factory").mkdir(exist_ok=True)
    (repo_dir / ".factory" / "Dockerfile.sandbox").write_text("FROM alpine:3.20\n", encoding="utf-8")
    (repo_dir / ".factory.yml").write_text(
        "stack: rust\n"
        "commands:\n"
        "  test: 'echo test-ok'\n"
        "sandbox:\n"
        "  backend: docker\n"
        "  dockerfile: .factory/Dockerfile.sandbox\n"
        "  xvfb: true\n"
        "  ui_verification:\n"
        "    enabled: true\n"
        "    mode: desktop\n"
        "    test_command: 'echo desktop-ok'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def test_cli_sandbox_check_passes_with_mocked_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    _init_local_git_repo(repo_dir)
    cfg_path = tmp_path / "factory.yml"
    cfg_path.write_text(
        f"target_repo: 'owner/demo'\n"
        f"state_dir: '{tmp_path / 'state'}'\n"
        f"sandbox:\n"
        f"  allow_custom_dockerfile: true\n",
        encoding="utf-8",
    )

    def fake_preflight(self: Any, repo_path: Path | None = None) -> dict[str, Any]:
        assert repo_path == repo_dir.resolve()
        return {
            "backend": "docker",
            "runtime_binary": "docker",
            "image": "softwarefactory-sandbox-owner-demo:deadbeef1234",
            "built": True,
            "pulled": False,
            "xvfb_verified": True,
        }

    monkeypatch.setattr(
        "software_factory.workspace.docker_runner.DockerWorkspaceRunner.preflight",
        fake_preflight,
    )

    result = runner.invoke(
        app,
        ["sandbox", "check", "--config", str(cfg_path), "--repo-path", str(repo_dir)],
    )
    assert result.exit_code == 0, result.output
    assert "Sandbox preflight PASSED" in result.output
    assert "xvfb-run=ok" in result.output


def test_cli_sandbox_check_rejects_disallowed_custom_dockerfile(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo-blocked"
    _init_local_git_repo(repo_dir)
    cfg_path = tmp_path / "factory.yml"
    cfg_path.write_text(
        f"target_repo: 'owner/demo'\n"
        f"state_dir: '{tmp_path / 'state'}'\n"
        f"sandbox:\n"
        f"  allow_custom_dockerfile: false\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        ["sandbox", "check", "--config", str(cfg_path), "--repo-path", str(repo_dir)],
    )
    assert result.exit_code == 1
    assert "allow_custom_dockerfile" in result.output


def test_cli_sandbox_smoke_runs_checks_ui_verification_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo-smoke"
    _init_local_git_repo(repo_dir)
    cfg_path = tmp_path / "factory.yml"
    artifacts_out = tmp_path / "smoke-artifacts"
    cfg_path.write_text(
        f"target_repo: 'owner/demo'\n"
        f"default_branch: 'main'\n"
        f"state_dir: '{tmp_path / 'state'}'\n"
        f"sandbox:\n"
        f"  allow_custom_dockerfile: true\n",
        encoding="utf-8",
    )

    cleanup_called = {"stopped": False}

    def fake_preflight(self: Any, repo_path: Path | None = None) -> dict[str, Any]:
        self._resolved_image_tag = "softwarefactory-sandbox-owner-demo:1234567890ab"
        self._preflight_done = True
        return {
            "backend": "docker",
            "runtime_binary": "docker",
            "image": self._resolved_image_tag,
            "built": False,
            "pulled": False,
            "xvfb_verified": True,
        }

    def fake_ensure_container(self: Any, handle: WorkspaceHandle) -> str:
        handle.container_id = "cid-smoke-1"
        handle.container_name = "sf-sandbox-smoke"
        return "cid-smoke-1"

    def fake_run_command(
        self: Any,
        handle: WorkspaceHandle,
        command: str,
        name: str = "shell",
        timeout_seconds: int = 120,
        **kwargs: Any,
    ) -> CommandEvidence:
        if name == "desktop_test":
            art = handle.worktree_path / ".factory-ui-artifacts"
            art.mkdir(parents=True, exist_ok=True)
            (art / "smoke-shot.png").write_bytes(_TINY_PNG)
        return CommandEvidence(name=name, command=command, exit_code=0, stdout="ok")

    def fake_stop_container(self: Any, handle: WorkspaceHandle) -> None:
        cleanup_called["stopped"] = True
        handle.container_id = None

    monkeypatch.setattr(
        "software_factory.workspace.docker_runner.DockerWorkspaceRunner.preflight",
        fake_preflight,
    )
    monkeypatch.setattr(
        "software_factory.workspace.docker_runner.DockerWorkspaceRunner.ensure_container",
        fake_ensure_container,
    )
    monkeypatch.setattr(
        "software_factory.workspace.docker_runner.DockerWorkspaceRunner.run_command",
        fake_run_command,
    )
    monkeypatch.setattr(
        "software_factory.workspace.docker_runner.DockerWorkspaceRunner.stop_container",
        fake_stop_container,
    )

    result = runner.invoke(
        app,
        [
            "sandbox",
            "smoke",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--artifacts-dir",
            str(artifacts_out),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Sandbox smoke PASSED" in result.output
    assert cleanup_called["stopped"] is True
    assert (artifacts_out / "ui_verification.json").is_file()
    assert (artifacts_out / "screenshots" / "smoke-shot.png").is_file()
