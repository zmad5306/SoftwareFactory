#!/usr/bin/env python3
"""Disposable end-to-end sandbox harness demonstrating the full SoftwareFactory v1 loop.

Runs without external API keys or GitHub network calls by using:
- A real disposable bare git origin repo + real `GitWorktreeRunner` + real `pytest` execution
- `InMemoryGitHubControlPlane` simulating Issues, Labels, PRs, and out-of-band review feedback
- A deterministic scripted agent backend exercising all 6 LangGraph roles + SQLite checkpoints

Scenarios verified in one run:
1. Priority ordering (`priority:P1` picked before `priority:P2`) & dependency blocking (`#3` waits on `#1`).
2. Out-of-order detection (Architect blocks `#2` for missing prerequisite -> factory moves on).
3. Happy-path 6-role run for `#1` (with real `pytest` verification) -> PR #100 (`status:ready-for-uat`).
4. Conflicting commit lands on `main`, out-of-band reviewer comments + sets `status:changes-requested` on `#1`.
5. Preemption + autonomous merge conflict resolution + rework re-entering at Architect -> PR #100 updated.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from software_factory.config import FactoryConfig, GuardrailsConfig
from software_factory.github_client import InMemoryGitHubControlPlane
from software_factory.llm import LLMResponse, ToolCallRequest
from software_factory.models import RoleName, StatusLabel, TokenUsage
from software_factory.orchestrator import FactoryOrchestrator

console = Console()


def _git(args: list[str], cwd: Path) -> None:
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "Sandbox User"
    env["GIT_AUTHOR_EMAIL"] = "sandbox@local"
    env["GIT_COMMITTER_NAME"] = "Sandbox User"
    env["GIT_COMMITTER_EMAIL"] = "sandbox@local"
    subprocess.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, env=env
    )


def _resp(payload: dict[str, Any]) -> LLMResponse:
    return LLMResponse(
        content=json.dumps(payload),
        usage=TokenUsage(
            prompt_tokens=160, cached_tokens=60, completion_tokens=100, estimated_cost_usd=0.0005
        ),
    )


class SandboxAgentBackend:
    """Deterministic multi-scenario backend for the local sandbox harness."""

    def __init__(self, phase: str) -> None:
        self.phase = phase
        self._dev_step = 0

    def complete(
        self,
        role: RoleName,
        model_config: Any,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        if role == RoleName.PRODUCT_OWNER:
            return _resp(
                {
                    "decision": "proceed",
                    "summary": "Normalized issue scope and acceptance criteria.",
                    "acceptance_criteria": [
                        "Feature implemented cleanly in calculator.py",
                        "Automated pytest suite passes",
                    ],
                    "out_of_scope": [],
                }
            )

        if role == RoleName.ARCHITECT:
            if self.phase == "block_issue_2":
                return _resp(
                    {
                        "decision": "blocked",
                        "blocked_reason": "Required AuditLogger module does not exist in main yet.",
                        "missing_prerequisites": ["Implement core AuditLogger"],
                    }
                )
            return _resp(
                {
                    "decision": "proceed",
                    "plan_summary": "Update calculator.py and test_calculator.py cleanly.",
                    "files_to_modify": ["calculator.py", "test_calculator.py"],
                    "test_plan": ["pytest -q"],
                    "conflict_resolution_strategy": (
                        "Keep subtract() from main and multiply() from branch."
                        if self.phase == "rework_conflict"
                        else ""
                    ),
                }
            )

        if role == RoleName.DEVELOPER:
            if self._dev_step == 0:
                self._dev_step += 1
                if self.phase == "issue_1":
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="s1",
                                name="write_file",
                                arguments={
                                    "path": "calculator.py",
                                    "content": (
                                        "def add(a: int, b: int) -> int:\n"
                                        "    return a + b\n\n\n"
                                        "def multiply(a: int, b: int) -> int:\n"
                                        "    return a * b\n"
                                    ),
                                },
                            ),
                            ToolCallRequest(
                                id="s2",
                                name="write_file",
                                arguments={
                                    "path": "test_calculator.py",
                                    "content": (
                                        "from calculator import add, multiply\n\n\n"
                                        "def test_add() -> None:\n"
                                        "    assert add(2, 3) == 5\n\n\n"
                                        "def test_multiply() -> None:\n"
                                        "    assert multiply(3, 4) == 12\n"
                                    ),
                                },
                            ),
                        ],
                        usage=TokenUsage(
                            prompt_tokens=200, completion_tokens=120, estimated_cost_usd=0.0008
                        ),
                    )
                if self.phase == "rework_conflict":
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="r1",
                                name="write_file",
                                arguments={
                                    "path": "calculator.py",
                                    "content": (
                                        "def add(a: int, b: int) -> int:\n"
                                        "    return a + b\n\n\n"
                                        "def subtract(a: int, b: int) -> int:\n"
                                        "    return a - b\n\n\n"
                                        "def multiply(a: int, b: int) -> int:\n"
                                        '    """Multiply two integers."""\n'
                                        "    return a * b\n"
                                    ),
                                },
                            ),
                            ToolCallRequest(
                                id="r2",
                                name="write_file",
                                arguments={
                                    "path": "test_calculator.py",
                                    "content": (
                                        "from calculator import add, multiply, subtract\n\n\n"
                                        "def test_add() -> None:\n"
                                        "    assert add(2, 3) == 5\n\n\n"
                                        "def test_subtract() -> None:\n"
                                        "    assert subtract(9, 4) == 5\n\n\n"
                                        "def test_multiply() -> None:\n"
                                        "    assert multiply(3, 4) == 12\n"
                                        "    assert multiply(-2, 5) == -10\n"
                                    ),
                                },
                            ),
                        ],
                        usage=TokenUsage(
                            prompt_tokens=220, completion_tokens=140, estimated_cost_usd=0.0009
                        ),
                    )
            return _resp(
                {
                    "summary": f"Completed developer phase ({self.phase}).",
                    "files_changed": ["calculator.py", "test_calculator.py"],
                    "conflicts_resolved": self.phase == "rework_conflict",
                    "local_checks_passed": True,
                }
            )

        if role == RoleName.CODE_REVIEWER:
            return _resp(
                {"decision": "approve", "summary": "Code diff looks clean.", "findings": []}
            )

        if role == RoleName.QA_TESTER:
            return _resp(
                {
                    "decision": "pass",
                    "summary": "Deterministic pytest suite passed.",
                    "failures": [],
                }
            )

        return _resp(
            {
                "decision": "accept",
                "summary": "All acceptance criteria satisfied.",
                "criteria_results": [
                    {
                        "criterion": "Feature implemented cleanly",
                        "passed": True,
                        "evidence": "Verified in diff",
                    },
                    {
                        "criterion": "Automated pytest suite passes",
                        "passed": True,
                        "evidence": "pytest exit 0",
                    },
                ],
            }
        )


def run_sandbox() -> None:
    with tempfile.TemporaryDirectory(prefix="software-factory-sandbox-") as tmp:
        root = Path(tmp)
        origin = root / "origin.git"
        seed = root / "seed"
        origin.mkdir()
        seed.mkdir()

        _git(["init", "--bare", "-b", "main"], cwd=origin)
        _git(["init", "-b", "main"], cwd=seed)
        _git(["remote", "add", "origin", str(origin)], cwd=seed)
        (seed / ".factory.yml").write_text(
            'stack: python\ncommands:\n  test: "pytest -q"\n',
            encoding="utf-8",
        )
        (seed / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
        )
        (seed / "test_calculator.py").write_text(
            "from calculator import add\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        _git(["add", "-A"], cwd=seed)
        _git(["commit", "-m", "chore: initial commit"], cwd=seed)
        _git(["push", "-u", "origin", "main"], cwd=seed)

        cfg = FactoryConfig(
            target_repo="sandbox/calculator",
            default_branch="main",
            state_dir=root / ".factory-state",
            repo_clone_url=str(origin),
            guardrails=GuardrailsConfig(max_rework_cycles=3),
        )
        github = InMemoryGitHubControlPlane("sandbox/calculator")
        github.ensure_factory_labels()

        # Issue #2 is P0 but out-of-order; Issue #1 is P1 ready; Issue #3 depends on #1.
        github.create_issue(
            number=1,
            title="Add multiply function",
            labels=[StatusLabel.READY.value, "priority:P1"],
            body="## Acceptance Criteria\n- [ ] Export multiply(a, b)\n- [ ] Add unit tests\n",
        )
        github.create_issue(
            number=2,
            title="Wire AuditLogger into calculator",
            labels=[StatusLabel.READY.value, "priority:P0"],
            body="Expects AuditLogger module (not yet implemented).",
        )
        github.create_issue(
            number=3,
            title="Add power function using multiply",
            labels=[StatusLabel.READY.value, "priority:P0"],
            body="<!-- factory-meta\ndepends_on: [#1]\n-->\nDepends on multiply.",
        )

        # Run 1: P0 issue #2 picked first -> Architect detects missing prerequisite -> status:blocked.
        orch = FactoryOrchestrator(cfg, github=github, gateway=SandboxAgentBackend("block_issue_2"))
        r1 = orch.run_next()
        assert r1 is not None and r1.issue_number == 2 and r1.final_status == StatusLabel.BLOCKED

        # Run 2: Issue #3 still waits on #1 -> Issue #1 runs full 6-role pipeline -> PR #100 ready-for-uat.
        orch = FactoryOrchestrator(cfg, github=github, gateway=SandboxAgentBackend("issue_1"))
        r2 = orch.run_next()
        assert (
            r2 is not None and r2.issue_number == 1 and r2.final_status == StatusLabel.READY_FOR_UAT
        )

        # Conflicting change lands on main; upstream reviewer requests changes on PR #100.
        (seed / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n\ndef subtract(a: int, b: int) -> int:\n    return a - b\n",
            encoding="utf-8",
        )
        (seed / "test_calculator.py").write_text(
            "from calculator import add, subtract\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n\ndef test_subtract() -> None:\n    assert subtract(5, 2) == 3\n",
            encoding="utf-8",
        )
        _git(["add", "-A"], cwd=seed)
        _git(["commit", "-m", "feat: add subtract on main"], cwd=seed)
        _git(["push", "origin", "main"], cwd=seed)

        github.add_pr_comment(
            100, "Add docstring to multiply and test negative numbers.", author="upstream-reviewer"
        )
        github.set_status_label(1, StatusLabel.CHANGES_REQUESTED)

        # Run 3: Rework preempts queue, merges origin/main, resolves conflict autonomously, updates PR #100!
        orch = FactoryOrchestrator(
            cfg, github=github, gateway=SandboxAgentBackend("rework_conflict")
        )
        r3 = orch.run_next()
        assert (
            r3 is not None
            and r3.issue_number == 1
            and r3.is_rework
            and r3.final_status == StatusLabel.READY_FOR_UAT
        )

        table = Table(title="SoftwareFactory Sandbox E2E Results")
        table.add_column("Run")
        table.add_column("Issue")
        table.add_column("Mode")
        table.add_column("Final Status")
        table.add_column("PR")
        table.add_column("Tokens")
        for idx, res in enumerate([r1, r2, r3], start=1):
            table.add_row(
                str(idx),
                f"#{res.issue_number} {res.issue_title}",
                "Rework (conflict resolved)" if res.is_rework else "New",
                res.final_status.value,
                f"#{res.pr_number}" if res.pr_number else "-",
                f"{res.usage.total_tokens:,}",
            )
        console.print(table)
        console.print("[bold green]Sandbox E2E harness passed all checks![/bold green]")


if __name__ == "__main__":
    run_sandbox()
