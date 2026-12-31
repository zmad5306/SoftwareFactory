"""Shared pytest fixtures: disposable bare git repos and scripted deterministic LLM gateway."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from vibefab.config import (
    AdversarialSecurityConfig,
    FactoryConfig,
    GuardrailsConfig,
    RouterConfig,
)
from vibefab.llm import LLMResponse
from vibefab.models import RoleName, TokenUsage


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "Test User"
    env["GIT_AUTHOR_EMAIL"] = "test@local"
    env["GIT_COMMITTER_NAME"] = "Test User"
    env["GIT_COMMITTER_EMAIL"] = "test@local"
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )


def create_disposable_git_origin(tmp_path: Path) -> tuple[Path, Path]:
    """Create a bare origin repo seeded with a minimal Python project + pytest suite."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    origin.mkdir()
    seed.mkdir()

    _git(["init", "--bare", "-b", "main"], cwd=origin)
    _git(["init", "-b", "main"], cwd=seed)
    _git(["remote", "add", "origin", str(origin)], cwd=seed)

    (seed / ".factory.yml").write_text(
        'stack: python\ncommands:\n  test: "pytest -q"\ntimeouts:\n  command_seconds: 60\n',
        encoding="utf-8",
    )
    (seed / "calculator.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (seed / "test_calculator.py").write_text(
        "from calculator import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    _git(["add", "-A"], cwd=seed)
    _git(["commit", "-m", "chore: initial calculator project"], cwd=seed)
    _git(["push", "-u", "origin", "main"], cwd=seed)
    return origin, seed


def push_main_commit(seed: Path, files: dict[str, str], message: str) -> None:
    """Commit and push direct changes onto origin/main from the seed checkout."""
    _git(["checkout", "main"], cwd=seed)
    _git(["pull", "--ff-only", "origin", "main"], cwd=seed)
    for rel_path, content in files.items():
        full = seed / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    _git(["add", "-A"], cwd=seed)
    _git(["commit", "-m", message], cwd=seed)
    _git(["push", "origin", "main"], cwd=seed)


class ScriptedGateway:
    """Deterministic LLMGateway for tests and local sandbox runs."""

    def __init__(
        self,
        handler: Callable[[RoleName, list[dict[str, Any]], int], LLMResponse],
    ) -> None:
        self._handler = handler
        self.calls: list[tuple[RoleName, list[dict[str, Any]]]] = []
        self._role_counts: dict[RoleName, int] = {}

    def complete(
        self,
        role: RoleName,
        model_config: Any,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        call_idx = self._role_counts.get(role, 0)
        self._role_counts[role] = call_idx + 1
        self.calls.append((role, list(messages)))
        return self._handler(role, messages, call_idx)


def json_response(payload: dict[str, Any], tokens: int = 200, cost: float = 0.001) -> LLMResponse:
    return LLMResponse(
        content=json.dumps(payload),
        usage=TokenUsage(
            prompt_tokens=tokens // 2,
            cached_tokens=tokens // 4,
            completion_tokens=tokens // 2,
            estimated_cost_usd=cost,
        ),
    )


@pytest.fixture
def disposable_repo(tmp_path: Path) -> tuple[Path, Path]:
    return create_disposable_git_origin(tmp_path)


@pytest.fixture
def factory_config(tmp_path: Path, disposable_repo: tuple[Path, Path]) -> FactoryConfig:
    origin, _ = disposable_repo
    return FactoryConfig(
        target_repo="sandbox/calculator",
        default_branch="main",
        state_dir=tmp_path / ".factory-state",
        repo_clone_url=str(origin),
        guardrails=GuardrailsConfig(
            max_rework_cycles=3,
            max_tokens_per_issue=100_000,
            max_cost_usd_per_issue=1.00,
            command_timeout_seconds=60,
            skip_qa_llm_when_deterministic_passes=False,
        ),
        adversarial_security=AdversarialSecurityConfig(enabled=False),
        router=RouterConfig(frontier_plan_enabled=False),
    )
