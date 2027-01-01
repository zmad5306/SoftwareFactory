"""Tests for Multi-Step Fresh-Context Build Execution, Router Re-Alignment, and UI Progress."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response

from vibefab.audit import AuditStore
from vibefab.config import (
    ExternalUATConfig,
    FactoryConfig,
    RouterConfig,
    TargetRepoConfig,
)
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.issue_parser import parse_issue_metadata
from vibefab.llm import LLMResponse, ToolCallRequest
from vibefab.models import (
    ArchitectOutput,
    BuildStep,
    GitHubIssue,
    RoleName,
    StatusLabel,
)
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.refinement.deterministic import run_deterministic_dor_checks
from vibefab.refinement.models import DraftStory, GroundingReport, RefinementDraft
from vibefab.router import (
    evaluate_plan_route,
    evaluate_pre_build_route,
    evaluate_pre_merge_route,
)
from vibefab.ui.runtime import FactoryRuntimeManager


def _make_orchestrator(
    factory_config: FactoryConfig,
    github: InMemoryGitHubControlPlane,
    gateway: ScriptedGateway,
    *,
    on_event: Any = None,
) -> tuple[FactoryOrchestrator, list[str]]:
    orch = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=gateway,
        on_event=on_event,
    )
    commit_messages: list[str] = []
    orig_commit_all = orch.workspace.commit_all

    def _spy_commit_all(handle: Any, message: str) -> bool:
        committed = orig_commit_all(handle, message)
        if committed:
            commit_messages.append(message)
        return committed

    orch.workspace.commit_all = _spy_commit_all  # type: ignore[method-assign]
    return orch, commit_messages


# ---------------------------------------------------------------------------
# 1. End-to-End Multi-Step Fresh-Context Build Execution on ONE Branch
# ---------------------------------------------------------------------------


def test_multi_step_build_fresh_context_compass_refresh_allowlist_and_checkpoints(
    factory_config: FactoryConfig,
) -> None:
    factory_config.router = RouterConfig(
        enabled=True,
        frontier_plan_enabled=False,
        multi_step_build_enabled=True,
        local_auto_merge_enabled=False,
    )
    factory_config.external_uat = ExternalUATConfig(enabled=False)

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=42,
        title="Implement storage driver with key helper, driver, and wiring",
        body=(
            "Implement a cohesive storage feature (~900 LOC) with:\n"
            "1. Key helper in `helpers.py` (`normalize_key`)\n"
            "2. Driver in `driver.py` using `normalize_key`\n"
            "3. End-to-end wiring in `wiring.py`\n\n"
            "## Acceptance Criteria\n"
            "- [ ] `helpers.py` exports `normalize_key`\n"
            "- [ ] `driver.py` uses `normalize_key`\n"
            "- [ ] `wiring.py` wires the driver end-to-end\n"
        ),
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    build_step_initial_prompts: list[str] = []
    build_step_initial_msg_counts: list[int] = []
    out_of_step_write_blocked = False

    def handler(role: RoleName, messages: list[dict[str, Any]], call_idx: int) -> LLMResponse:
        nonlocal out_of_step_write_blocked
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Implement helpers, driver, and wiring.",
                    "acceptance_criteria": [
                        "helpers.py exports normalize_key",
                        "driver.py uses normalize_key",
                        "wiring.py wires driver end-to-end",
                    ],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "3-step seam-aligned implementation.",
                    "files_to_modify": [
                        "helpers.py",
                        "test_helpers.py",
                        "driver.py",
                        "test_driver.py",
                        "wiring.py",
                        "test_wiring.py",
                    ],
                    "test_plan": ["pytest -q"],
                    "build_brief": ["Keep normalize_key pure and deterministic"],
                    "targeted_test_command": "pytest -q",
                    "build_steps": [
                        {
                            "step_id": "step-1",
                            "title": "Key normalizer helper + unit tests",
                            "goal": "Create helpers.py with normalize_key and test_helpers.py.",
                            "files_to_modify": ["helpers.py", "test_helpers.py"],
                            "invariants": ["Strip leading/trailing slashes"],
                            "targeted_test_command": "pytest test_helpers.py -q",
                            "estimated_loc": 200,
                        },
                        {
                            "step_id": "step-2",
                            "title": "Driver module + unit tests",
                            "goal": "Create driver.py importing normalize_key from helpers.py.",
                            "files_to_modify": ["driver.py", "test_driver.py"],
                            "invariants": ["Always call normalize_key before lookup"],
                            "targeted_test_command": "pytest test_driver.py -q",
                            "estimated_loc": 300,
                        },
                        {
                            "step_id": "step-3",
                            "title": "End-to-end wiring + integration tests",
                            "goal": "Create wiring.py connecting driver and test_wiring.py.",
                            "files_to_modify": ["wiring.py", "test_wiring.py"],
                            "invariants": ["No unwired orphan modules"],
                            "targeted_test_command": "pytest test_wiring.py -q",
                            "estimated_loc": 250,
                        },
                    ],
                    "risk_surfaces": [],
                    "conflict_resolution_strategy": "",
                    "blocked_reason": "",
                    "missing_prerequisites": [],
                }
            )
        if role == RoleName.BUILD:
            user_prompt = str(messages[1]["content"])
            # Track first turn of each fresh LLM conversation
            if len(messages) == 2:
                build_step_initial_prompts.append(user_prompt)
                build_step_initial_msg_counts.append(len(messages))

            if "`step-1`" in user_prompt and "### Active Step: ▶ `step-1`" in user_prompt:
                if len(messages) == 2:
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="s1-1",
                                name="write_file",
                                arguments={
                                    "path": "helpers.py",
                                    "content": (
                                        "def normalize_key(raw: str) -> str:\n"
                                        '    return raw.strip().strip("/")\n'
                                    ),
                                },
                            ),
                            ToolCallRequest(
                                id="s1-2",
                                name="write_file",
                                arguments={
                                    "path": "test_helpers.py",
                                    "content": (
                                        "from helpers import normalize_key\n\n\n"
                                        "def test_normalize_key() -> None:\n"
                                        '    assert normalize_key("/a/b/") == "a/b"\n'
                                    ),
                                },
                            ),
                        ]
                    )
                return json_response(
                    {
                        "summary": "Implemented normalize_key helper and unit test",
                        "files_changed": ["helpers.py", "test_helpers.py"],
                        "conflicts_resolved": True,
                        "local_checks_passed": True,
                        "notes": "",
                    }
                )

            if "### Active Step: ▶ `step-2`" in user_prompt:
                if len(messages) == 2:
                    # First attempt writing Step 3's file (`wiring.py`) to verify per-step write allowlist!
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="s2-blocked",
                                name="write_file",
                                arguments={
                                    "path": "wiring.py",
                                    "content": "# should be blocked by step-2 allowlist\n",
                                },
                            ),
                            ToolCallRequest(
                                id="s2-1",
                                name="write_file",
                                arguments={
                                    "path": "driver.py",
                                    "content": (
                                        "from helpers import normalize_key\n\n\n"
                                        "class SimpleDriver:\n"
                                        "    def resolve(self, key: str) -> str:\n"
                                        '        return f"drv:{normalize_key(key)}"\n'
                                    ),
                                },
                            ),
                            ToolCallRequest(
                                id="s2-2",
                                name="write_file",
                                arguments={
                                    "path": "test_driver.py",
                                    "content": (
                                        "from driver import SimpleDriver\n\n\n"
                                        "def test_driver_resolve() -> None:\n"
                                        '    assert SimpleDriver().resolve("/foo/") == "drv:foo"\n'
                                    ),
                                },
                            ),
                        ]
                    )
                # Verify tool response blocked the out-of-step write to wiring.py
                for msg in messages:
                    if msg.get("role") == "tool" and "wiring.py" in str(msg.get("content", "")):
                        content_low = str(msg.get("content", "")).lower()
                        if "not in" in content_low or "denied" in content_low or "blocked" in content_low or "allowlist" in content_low:
                            out_of_step_write_blocked = True
                return json_response(
                    {
                        "summary": "Implemented SimpleDriver using normalize_key",
                        "files_changed": ["driver.py", "test_driver.py"],
                        "conflicts_resolved": True,
                        "local_checks_passed": True,
                        "notes": "",
                    }
                )

            if "### Active Step: ▶ `step-3`" in user_prompt:
                if len(messages) == 2:
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="s3-1",
                                name="write_file",
                                arguments={
                                    "path": "wiring.py",
                                    "content": (
                                        "from driver import SimpleDriver\n\n\n"
                                        "def run_lookup(key: str) -> str:\n"
                                        "    return SimpleDriver().resolve(key)\n"
                                    ),
                                },
                            ),
                            ToolCallRequest(
                                id="s3-2",
                                name="write_file",
                                arguments={
                                    "path": "test_wiring.py",
                                    "content": (
                                        "from wiring import run_lookup\n\n\n"
                                        "def test_wiring_lookup() -> None:\n"
                                        '    assert run_lookup("/bar/") == "drv:bar"\n'
                                    ),
                                },
                            ),
                        ]
                    )
                return json_response(
                    {
                        "summary": "Wired SimpleDriver in wiring.py",
                        "files_changed": ["wiring.py", "test_wiring.py"],
                        "conflicts_resolved": True,
                        "local_checks_passed": True,
                        "notes": "",
                    }
                )

        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "All tests green.", "failures": []})
        if role == RoleName.CODE_REVIEW:
            return json_response({"decision": "approve", "summary": "Looks great.", "findings": []})
        if role == RoleName.ACCEPT:
            return json_response(
                {
                    "decision": "accept",
                    "summary": "All ACs satisfied.",
                    "criteria_results": [],
                    "feedback": "",
                }
            )
        raise AssertionError(f"Unexpected role {role} at call {call_idx}")

    events: list[dict[str, Any]] = []
    orch, commit_messages = _make_orchestrator(
        factory_config,
        github,
        ScriptedGateway(handler),
        on_event=events.append,
    )
    summary = orch.run_issue(42)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert summary.pr_number is not None
    assert summary.router_decisions is not None
    assert summary.router_decisions.pre_build is not None
    assert summary.router_decisions.pre_build.route == "multi_step_local_build"
    assert summary.router_decisions.pre_build.build_steps_count == 3

    # 3 fresh local LLM conversations (each started with exactly [system, user])
    assert len(build_step_initial_prompts) == 3
    assert build_step_initial_msg_counts == [2, 2, 2]

    # Step 2 received live-refreshed Symbol Compass showing `normalize_key` written in Step 1!
    step2_prompt = build_step_initial_prompts[1]
    assert "## Multi-Step Build Progress (Step 2/3:" in step2_prompt
    assert "✓ `step-1`:" in step2_prompt
    assert "### Active Step: ▶ `step-2`" in step2_prompt
    assert "○ `step-3`:" in step2_prompt
    assert "def normalize_key(raw: str) -> str" in step2_prompt
    assert "helpers.py" in step2_prompt  # from git diff --stat and Symbol Compass

    # Step 3 received live-refreshed Symbol Compass showing `SimpleDriver` written in Step 2!
    step3_prompt = build_step_initial_prompts[2]
    assert "✓ `step-1`:" in step3_prompt
    assert "✓ `step-2`:" in step3_prompt
    assert "class SimpleDriver" in step3_prompt

    # Out-of-step write from Step 2 to Step 3's file (`wiring.py`) was blocked!
    assert out_of_step_write_blocked is True

    # Local checkpoint commits created for each passing step, then clean Publish commit!
    assert any(msg.startswith("wip(step-1/3):") for msg in commit_messages)
    assert any(msg.startswith("wip(step-2/3):") for msg in commit_messages)
    assert any(msg.startswith("wip(step-3/3):") for msg in commit_messages)
    assert any(msg.startswith("feat: implement #42") for msg in commit_messages)

    # Origin branch has clean squashed history (no wip(step-...) commits pushed to PR!)
    origin_log = subprocess.run(
        ["git", "log", "--format=%s", f"main..{summary.branch_name}"],
        cwd=str(factory_config.repo_clone_url),
        capture_output=True,
        text=True,
        check=True,
    )
    pushed_subjects = [line.strip() for line in origin_log.stdout.splitlines() if line.strip()]
    assert len(pushed_subjects) == 1
    assert pushed_subjects[0].startswith("feat: implement #42")

    # Live progress events emitted for every step
    started_evs = [ev for ev in events if ev.get("type") == "build_step_started"]
    completed_evs = [ev for ev in events if ev.get("type") == "build_step_completed"]
    assert [ev["step_id"] for ev in started_evs] == ["step-1", "step-2", "step-3"]
    assert [ev["step_id"] for ev in completed_evs] == ["step-1", "step-2", "step-3"]
    assert all(ev["status"] == "completed" for ev in completed_evs)
    assert started_evs[1]["current_action"] == "Build step 2/3: Driver module + unit tests"

    # Exactly 1 PR opened
    pr = github.find_open_pr_for_issue(42)
    assert pr is not None
    assert pr.number == summary.pr_number


# ---------------------------------------------------------------------------
# 2. Per-Step Retry Preserves Earlier Checkpointed Steps
# ---------------------------------------------------------------------------


def test_multi_step_build_preserves_completed_steps_on_retry(
    factory_config: FactoryConfig,
) -> None:
    factory_config.router = RouterConfig(
        enabled=True,
        frontier_plan_enabled=False,
        multi_step_build_enabled=True,
        local_auto_merge_enabled=False,
    )
    factory_config.external_uat = ExternalUATConfig(enabled=False)

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=43,
        title="Add parser and evaluator in two steps",
        body="Add `parser.py` and `evaluator.py`.\n\n## Acceptance Criteria\n- [ ] Both pass tests",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    step1_invocations = 0
    step2_invocations = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], call_idx: int) -> LLMResponse:
        nonlocal step1_invocations, step2_invocations
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add parser and evaluator.",
                    "acceptance_criteria": ["Both pass tests"],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "2-step build",
                    "files_to_modify": ["parser.py", "test_parser.py", "evaluator.py", "test_evaluator.py"],
                    "test_plan": ["pytest -q"],
                    "build_brief": [],
                    "targeted_test_command": "pytest -q",
                    "build_steps": [
                        {
                            "step_id": "step-1",
                            "title": "Parser module",
                            "goal": "Create parser.py and test_parser.py",
                            "files_to_modify": ["parser.py", "test_parser.py"],
                            "invariants": [],
                            "targeted_test_command": "pytest test_parser.py -q",
                            "estimated_loc": 150,
                        },
                        {
                            "step_id": "step-2",
                            "title": "Evaluator module",
                            "goal": "Create evaluator.py and test_evaluator.py",
                            "files_to_modify": ["evaluator.py", "test_evaluator.py"],
                            "invariants": [],
                            "targeted_test_command": "pytest test_evaluator.py -q",
                            "estimated_loc": 200,
                        },
                    ],
                    "risk_surfaces": [],
                }
            )
        if role == RoleName.BUILD:
            user_prompt = str(messages[1]["content"])
            if "### Active Step: ▶ `step-1`" in user_prompt:
                if len(messages) == 2:
                    step1_invocations += 1
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="p1",
                                name="write_file",
                                arguments={
                                    "path": "parser.py",
                                    "content": "def parse_int(s: str) -> int:\n    return int(s.strip())\n",
                                },
                            ),
                            ToolCallRequest(
                                id="p2",
                                name="write_file",
                                arguments={
                                    "path": "test_parser.py",
                                    "content": (
                                        "from parser import parse_int\n\n\n"
                                        'def test_parse_int() -> None:\n    assert parse_int(" 7 ") == 7\n'
                                    ),
                                },
                            ),
                        ]
                    )
                return json_response(
                    {
                        "summary": "Parser implemented",
                        "files_changed": ["parser.py", "test_parser.py"],
                        "conflicts_resolved": True,
                        "local_checks_passed": True,
                        "notes": "",
                    }
                )

            if "### Active Step: ▶ `step-2`" in user_prompt:
                if len(messages) == 2:
                    step2_invocations += 1
                    if step2_invocations == 1:
                        # Write buggy evaluator so local verification fails on attempt 1
                        return LLMResponse(
                            tool_calls=[
                                ToolCallRequest(
                                    id="e1",
                                    name="write_file",
                                    arguments={
                                        "path": "evaluator.py",
                                        "content": (
                                            "from parser import parse_int\n\n\n"
                                            "def double_str(s: str) -> int:\n    return parse_int(s) * 3\n"
                                        ),
                                    },
                                ),
                                ToolCallRequest(
                                    id="e2",
                                    name="write_file",
                                    arguments={
                                        "path": "test_evaluator.py",
                                        "content": (
                                            "from evaluator import double_str\n\n\n"
                                            'def test_double_str() -> None:\n    assert double_str("5") == 10\n'
                                        ),
                                    },
                                ),
                            ]
                        )
                    # On fresh-context retry (attempt 2), fix the bug!
                    assert "Dev Fresh-Context Retry: 1" in user_prompt
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="e-fix",
                                name="write_file",
                                arguments={
                                    "path": "evaluator.py",
                                    "content": (
                                        "from parser import parse_int\n\n\n"
                                        "def double_str(s: str) -> int:\n    return parse_int(s) * 2\n"
                                    ),
                                },
                            ),
                        ]
                    )
                # Return Developer JSON without fixing during attempt 1 so completion gate fails and triggers fresh retry
                return json_response(
                    {
                        "summary": "Evaluator attempt",
                        "files_changed": ["evaluator.py", "test_evaluator.py"],
                        "conflicts_resolved": True,
                        "local_checks_passed": step2_invocations >= 2,
                        "notes": "",
                    }
                )

        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "OK", "failures": []})
        if role == RoleName.CODE_REVIEW:
            return json_response({"decision": "approve", "summary": "OK", "findings": []})
        if role == RoleName.ACCEPT:
            return json_response({"decision": "accept", "summary": "OK", "criteria_results": [], "feedback": ""})
        raise AssertionError(f"Unexpected role {role}")

    orch, commit_messages = _make_orchestrator(
        factory_config,
        github,
        ScriptedGateway(handler),
    )
    summary = orch.run_issue(43)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    # Step 1 ran ONCE and was NOT replayed when Step 2 retried!
    assert step1_invocations == 1
    assert step2_invocations == 2
    # Checkpoint commit for Step 1 happened once before Step 2 retried; Step 2 only committed after passing!
    step1_commits = [m for m in commit_messages if m.startswith("wip(step-1/2):")]
    step2_commits = [m for m in commit_messages if m.startswith("wip(step-2/2):")]
    assert len(step1_commits) == 1
    assert len(step2_commits) == 1


# ---------------------------------------------------------------------------
# 3. Rework Pass Skips Step-by-Step Replay & Allows Full Planned Allowlist
# ---------------------------------------------------------------------------


def test_rework_pass_skips_step_replay_and_allows_all_planned_files(
    factory_config: FactoryConfig,
) -> None:
    factory_config.router = RouterConfig(
        enabled=True,
        frontier_plan_enabled=False,
        multi_step_build_enabled=True,
        local_auto_merge_enabled=False,
    )
    factory_config.external_uat = ExternalUATConfig(enabled=False)

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=44,
        title="Two-step feature with code review rework",
        body="Add `alpha.py` and `beta.py`.\n\n## Acceptance Criteria\n- [ ] Both work",
        labels=[StatusLabel.READY.value, "priority:P2"],
    )

    rework_build_prompts: list[str] = []
    review_calls = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], call_idx: int) -> LLMResponse:
        nonlocal review_calls
        if role == RoleName.SPEC:
            return json_response(
                {"decision": "proceed", "summary": "Add alpha & beta.", "acceptance_criteria": ["Both work"]}
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "2 steps",
                    "files_to_modify": ["alpha.py", "beta.py", "test_ab.py"],
                    "test_plan": ["pytest test_ab.py -q"],
                    "build_steps": [
                        {
                            "step_id": "step-1",
                            "title": "Alpha",
                            "goal": "Write alpha.py",
                            "files_to_modify": ["alpha.py"],
                            "targeted_test_command": "pytest -q",
                            "estimated_loc": 100,
                        },
                        {
                            "step_id": "step-2",
                            "title": "Beta + tests",
                            "goal": "Write beta.py and test_ab.py",
                            "files_to_modify": ["beta.py", "test_ab.py"],
                            "targeted_test_command": "pytest test_ab.py -q",
                            "estimated_loc": 100,
                        },
                    ],
                    "risk_surfaces": [],
                }
            )
        if role == RoleName.BUILD:
            user_prompt = str(messages[1]["content"])
            if "### Active Step: ▶ `step-1`" in user_prompt:
                if len(messages) == 2:
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="a1",
                                name="write_file",
                                arguments={"path": "alpha.py", "content": "VAL = 1\n"},
                            )
                        ]
                    )
                return json_response(
                    {"summary": "alpha done", "files_changed": ["alpha.py"], "local_checks_passed": True}
                )
            if "### Active Step: ▶ `step-2`" in user_prompt:
                if len(messages) == 2:
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="b1",
                                name="write_file",
                                arguments={"path": "beta.py", "content": "from alpha import VAL\nOUT = VAL + 1\n"},
                            ),
                            ToolCallRequest(
                                id="b2",
                                name="write_file",
                                arguments={
                                    "path": "test_ab.py",
                                    "content": "from beta import OUT\n\n\ndef test_out() -> None:\n    assert OUT >= 2\n",
                                },
                            ),
                        ]
                    )
                return json_response(
                    {
                        "summary": "beta done",
                        "files_changed": ["beta.py", "test_ab.py"],
                        "local_checks_passed": True,
                    }
                )

            # Rework pass after Code Review rejection: must NOT be multi-step replay,
            # and MUST allow writing BOTH alpha.py AND beta.py in ONE pass!
            if len(messages) == 2:
                rework_build_prompts.append(user_prompt)
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="rw-a",
                            name="write_file",
                            arguments={"path": "alpha.py", "content": "VAL = 10\n"},
                        ),
                        ToolCallRequest(
                            id="rw-b",
                            name="write_file",
                            arguments={"path": "beta.py", "content": "from alpha import VAL\nOUT = VAL + 5\n"},
                        ),
                    ]
                )
            # Confirm neither write was blocked by allowlist
            for msg in messages:
                if msg.get("role") == "tool":
                    assert "allowlist" not in str(msg.get("content", "")).lower()
            return json_response(
                {
                    "summary": "Updated both alpha.py and beta.py in single rework pass",
                    "files_changed": ["alpha.py", "beta.py"],
                    "local_checks_passed": True,
                }
            )

        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "OK", "failures": []})
        if role == RoleName.CODE_REVIEW:
            review_calls += 1
            if review_calls == 1:
                return json_response(
                    {
                        "decision": "reject",
                        "summary": "Update VAL in alpha.py and OUT in beta.py.",
                        "findings": [
                            {
                                "severity": "major",
                                "file": "alpha.py",
                                "line": 1,
                                "message": "Use VAL = 10 and OUT = VAL + 5",
                                "suggestion": "Update alpha.py and beta.py",
                            }
                        ],
                    }
                )
            return json_response({"decision": "approve", "summary": "Approved.", "findings": []})
        if role == RoleName.ACCEPT:
            return json_response({"decision": "accept", "summary": "Accepted.", "criteria_results": [], "feedback": ""})
        raise AssertionError(f"Unexpected role {role}")

    orch, _ = _make_orchestrator(factory_config, github, ScriptedGateway(handler))
    summary = orch.run_issue(44)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert summary.rework_cycles == 1
    assert len(rework_build_prompts) == 1
    # Rework pass ran as normal single-pass rework (no Multi-Step Build Progress header)
    assert "## Multi-Step Build Progress" not in rework_build_prompts[0]
    assert "Rework Cycle: 1" in rework_build_prompts[0]


# ---------------------------------------------------------------------------
# 4. Router Re-Alignment: Frontier Plan + Multi-Step Local Build vs Auto-Split
# ---------------------------------------------------------------------------


def test_router_plan_and_pre_build_multi_step_alignment() -> None:
    cfg = FactoryConfig(target_repo="owner/veil", router=RouterConfig(enabled=True))
    target = TargetRepoConfig()

    # A. evaluate_plan_route: routine large human story (~1,200 LOC) -> frontier_plan (`fast`)
    large_driver_issue = GitHubIssue(
        number=63,
        title="[Story] Google Drive Blind Storage Driver",
        body=(
            "Implement complete Google Drive storage backend (~1,200 LOC) in "
            "`crates/veil-storage/src/gdrive.rs` with bounded JSON serializer, "
            "mock harness, and conformance suite."
        ),
        labels=[StatusLabel.READY.value, "story"],
    )
    plan_dec = evaluate_plan_route(
        config=cfg,
        target_config=target,
        issue=large_driver_issue,
        metadata=parse_issue_metadata(large_driver_issue),
    )
    assert plan_dec.route == "frontier_plan"
    assert plan_dec.frontier_tier == "fast"
    assert any("threshold for frontier planning" in r.lower() for r in plan_dec.reasons)

    # B. evaluate_plan_route: 6+ file path hints -> frontier_plan (`fast`)
    many_hints_issue = GitHubIssue(
        number=64,
        title="[Story] Multi-file vertical feature",
        body=(
            "Touch `src/a.py`, `src/b.py`, `src/c.py`, `src/d.py`, `src/e.py`, `src/f.py`."
        ),
        labels=[StatusLabel.READY.value],
    )
    hints_dec = evaluate_plan_route(
        config=cfg,
        target_config=target,
        issue=many_hints_issue,
        metadata=parse_issue_metadata(many_hints_issue),
    )
    assert hints_dec.route == "frontier_plan"
    assert hints_dec.frontier_tier == "fast"
    assert any("local planning limit" in r.lower() for r in hints_dec.reasons)

    # C. evaluate_plan_route: large story touching adversarial_security_paths -> frontier_plan (`standard`)
    adv_large_issue = GitHubIssue(
        number=65,
        title="[Story] Keystore v4 rotation (~900 LOC)",
        body="Update `crates/veil-crypto/src/keystore.rs` (~900 LOC).",
        labels=[StatusLabel.READY.value],
    )
    adv_dec = evaluate_plan_route(
        config=cfg,
        target_config=target,
        issue=adv_large_issue,
        metadata=parse_issue_metadata(adv_large_issue),
    )
    assert adv_dec.route == "frontier_plan"
    assert adv_dec.frontier_tier == "standard"

    # D. evaluate_pre_build_route: cohesive 1,200 LOC human story with 4 valid steps -> multi_step_local_build!
    cohesive_plan = ArchitectOutput(
        plan_summary="4-step Google Drive driver implementation",
        files_to_modify=[
            "crates/veil-storage/src/gdrive/mod.rs",
            "crates/veil-storage/src/gdrive/json.rs",
            "crates/veil-storage/src/gdrive/client.rs",
            "crates/veil-storage/src/gdrive/upload.rs",
            "crates/veil-storage/src/lib.rs",
            "crates/veil-storage/tests/mock_gdrive.rs",
            "crates/veil-storage/tests/conformance_gdrive.rs",
        ],
        build_steps=[
            BuildStep(
                step_id="step-1",
                title="Bounded JSON serializer + unit tests",
                goal="Implement JSON helper",
                files_to_modify=["crates/veil-storage/src/gdrive/json.rs"],
                targeted_test_command="cargo test -p veil-storage gdrive::json",
                estimated_loc=250,
            ),
            BuildStep(
                step_id="step-2",
                title="Core Drive client + upload sessions",
                goal="Implement Drive client",
                files_to_modify=[
                    "crates/veil-storage/src/gdrive/client.rs",
                    "crates/veil-storage/src/gdrive/upload.rs",
                ],
                targeted_test_command="cargo test -p veil-storage gdrive::client",
                estimated_loc=350,
            ),
            BuildStep(
                step_id="step-3",
                title="StorageBackend wiring",
                goal="Wire module in lib.rs",
                files_to_modify=[
                    "crates/veil-storage/src/gdrive/mod.rs",
                    "crates/veil-storage/src/lib.rs",
                ],
                targeted_test_command="cargo test -p veil-storage gdrive",
                estimated_loc=250,
            ),
            BuildStep(
                step_id="step-4",
                title="Mock server + conformance suite",
                goal="Add mock server and conformance tests",
                files_to_modify=[
                    "crates/veil-storage/tests/mock_gdrive.rs",
                    "crates/veil-storage/tests/conformance_gdrive.rs",
                ],
                targeted_test_command="cargo test -p veil-storage --test conformance_gdrive",
                estimated_loc=350,
            ),
        ],
    )
    pre_build = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=large_driver_issue,
        metadata=parse_issue_metadata(large_driver_issue),
        architect_output=cohesive_plan,
    )
    assert pre_build.route == "multi_step_local_build"
    assert pre_build.build_steps_count == 4
    assert pre_build.frontier_tier == "none"

    # E. Truly epic-sized (> max_single_pr_loc=2500) -> auto_split even with build_steps!
    epic_issue = GitHubIssue(
        number=66,
        title="[Epic] Build all 4 cloud drivers",
        body="Estimated LOC: 3200 across S3, Drive, OneDrive, Dropbox.",
        labels=[StatusLabel.READY.value],
    )
    epic_pre_build = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=epic_issue,
        metadata=parse_issue_metadata(epic_issue),
        architect_output=cohesive_plan,
    )
    assert epic_pre_build.route == "auto_split"

    # F. > max_single_pr_subsystems (4 subsystems > 3) -> auto_split even with build_steps!
    four_subsys_plan = ArchitectOutput(
        plan_summary="Touch 4 crates",
        files_to_modify=[
            "crates/veil-core/src/a.rs",
            "crates/veil-storage/src/b.rs",
            "crates/veil-server/src/c.rs",
            "crates/veil-cli/src/d.rs",
        ],
        build_steps=[
            BuildStep(
                step_id="step-1",
                title="Core + storage",
                goal="Update core & storage",
                files_to_modify=["crates/veil-core/src/a.rs", "crates/veil-storage/src/b.rs"],
                estimated_loc=200,
            ),
            BuildStep(
                step_id="step-2",
                title="Server + CLI",
                goal="Update server & CLI",
                files_to_modify=["crates/veil-server/src/c.rs", "crates/veil-cli/src/d.rs"],
                estimated_loc=200,
            ),
        ],
    )
    four_subsys_dec = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=large_driver_issue,
        metadata=parse_issue_metadata(large_driver_issue),
        architect_output=four_subsys_plan,
    )
    assert four_subsys_dec.route == "auto_split"

    # G. Oversized individual step (>500 LOC) -> auto_split (Plan failed to decompose into local-sized steps)
    bad_step_plan = ArchitectOutput(
        plan_summary="Bad decomposition",
        files_to_modify=[
            "crates/veil-storage/src/a.rs",
            "crates/veil-storage/src/b.rs",
            "crates/veil-storage/src/c.rs",
            "crates/veil-storage/src/d.rs",
            "crates/veil-storage/src/e.rs",
            "crates/veil-storage/src/f.rs",
            "crates/veil-storage/src/g.rs",
        ],
        build_steps=[
            BuildStep(
                step_id="step-1",
                title="Giant monolith step",
                goal="Do everything",
                files_to_modify=["crates/veil-storage/src/a.rs"],
                estimated_loc=900,
            ),
            BuildStep(
                step_id="step-2",
                title="Tests",
                goal="Add tests",
                files_to_modify=["crates/veil-storage/src/b.rs"],
                estimated_loc=200,
            ),
        ],
    )
    bad_step_dec = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=large_driver_issue,
        metadata=parse_issue_metadata(large_driver_issue),
        architect_output=bad_step_plan,
    )
    assert bad_step_dec.route == "auto_split"

    # H. Rework pass with multi-step plan -> multi_step_local_build; small rework with no steps -> local_build
    rework_dec = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=large_driver_issue,
        metadata=parse_issue_metadata(large_driver_issue),
        architect_output=cohesive_plan,
        is_rework=True,
    )
    assert rework_dec.route == "multi_step_local_build"
    small_rework_dec = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=large_driver_issue,
        metadata=parse_issue_metadata(large_driver_issue),
        architect_output=ArchitectOutput(
            plan_summary="Quick 1-file fix",
            files_to_modify=["crates/veil-storage/src/gdrive/json.rs"],
        ),
        is_rework=True,
    )
    assert small_rework_dec.route == "local_build"

    # I. Pre-Merge auto-merges clean low-risk PRs up to 1000 LOC / 12 files,
    #    and routes larger multi-step PRs (>1000 diff LOC) to Frontier Merge.
    medium_clean_diff = "diff --git a/gdrive.rs b/gdrive.rs\n@@ -0,0 +1,650 @@\n" + "\n".join(
        f"+let line_{i} = {i};" for i in range(650)
    )
    pre_merge_low = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=large_driver_issue,
        metadata=parse_issue_metadata(large_driver_issue),
        changed_files=cohesive_plan.files_to_modify,
        diff_text=medium_clean_diff,
        architect_output=cohesive_plan,
    )
    assert pre_merge_low.route == "local_auto_merge"
    assert pre_merge_low.diff_loc == 650

    big_diff = "diff --git a/gdrive.rs b/gdrive.rs\n@@ -0,0 +1,1150 @@\n" + "\n".join(
        f"+let line_{i} = {i};" for i in range(1150)
    )
    pre_merge = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=large_driver_issue,
        metadata=parse_issue_metadata(large_driver_issue),
        changed_files=cohesive_plan.files_to_modify,
        diff_text=big_diff,
        architect_output=cohesive_plan,
    )
    assert pre_merge.route == "frontier_merge"
    assert pre_merge.diff_loc == 1150


# ---------------------------------------------------------------------------
# 5. Deterministic DoR Gate 1 Human-Story Ceiling & UI Runtime Progress State
# ---------------------------------------------------------------------------


def test_deterministic_dor_gate_1_human_story_rules(tmp_path: Path) -> None:
    from vibefab.frontier.context import RepoRefinementContext

    grounding = GroundingReport(repo_full_name="owner/veil", base_branch="main")
    repo_ctx = RepoRefinementContext(
        repo_full_name="owner/veil",
        base_branch="main",
        repo_root=str(tmp_path),
        target_config=TargetRepoConfig(),
    )

    # Cohesive 1,400 LOC story across 9 files in 1 subsystem -> PASS Gate 1!
    cohesive_story = DraftStory(
        key="S1",
        title="[Story] Google Drive Storage Driver",
        problem_goal="Implement cohesive Google Drive storage backend (~1,400 LOC).",
        target_modules=[f"crates/veil-storage/src/gdrive/part_{i}.rs" for i in range(9)],
        contract_spec="Implements StorageBackend with bounded JSON parser and upload sessions.",
        frozen_boundaries=["Cargo.toml"],
        non_goals=["OAuth browser UI"],
        adversarial_edge_cases=[
            "302 redirect rejected fail-closed",
            "412 CAS collision returns Conflict",
            "Oversized response body aborted at limit+1",
        ],
        acceptance_criteria=[
            "cargo test -p veil-storage --test conformance_gdrive passes",
            "cargo clippy --workspace --all-targets -- -D warnings passes",
        ],
        verification_commands=["cargo test --workspace"],
        labels=["story", "area:storage"],
    )
    rep_ok = run_deterministic_dor_checks(
        draft=RefinementDraft(stories=[cohesive_story]),
        grounding=grounding,
        repo_path=tmp_path,
        repo_context=repo_ctx,
    )
    gate1_ok = next(g for g in rep_ok.stories[0].gates if g.gate_id == 1)
    assert gate1_ok.status == "pass"

    # Epic-sized >2,500 LOC story -> FAIL Gate 1!
    epic_story = cohesive_story.model_copy(
        update={"problem_goal": "Bundle S3, Drive, OneDrive, and Dropbox (~3,200 LOC)."}
    )
    rep_epic = run_deterministic_dor_checks(
        draft=RefinementDraft(stories=[epic_story]),
        grounding=grounding,
        repo_path=tmp_path,
        repo_context=repo_ctx,
    )
    gate1_epic = next(g for g in rep_epic.stories[0].gates if g.gate_id == 1)
    assert gate1_epic.status == "fail"
    assert "2,500" in gate1_epic.evidence

    # >3 unrelated subsystems -> FAIL Gate 1!
    multi_subsys_story = cohesive_story.model_copy(
        update={
            "target_modules": [
                "crates/veil-core/src/a.rs",
                "crates/veil-storage/src/b.rs",
                "crates/veil-server/src/c.rs",
                "crates/veil-cli/src/d.rs",
            ]
        }
    )
    rep_sub = run_deterministic_dor_checks(
        draft=RefinementDraft(stories=[multi_subsys_story]),
        grounding=grounding,
        repo_path=tmp_path,
        repo_context=repo_ctx,
    )
    gate1_sub = next(g for g in rep_sub.stories[0].gates if g.gate_id == 1)
    assert gate1_sub.status == "fail"
    assert "4 subsystems" in gate1_sub.evidence


def test_ui_runtime_tracks_build_steps_and_router_decision(tmp_path: Path) -> None:
    cfg = FactoryConfig(target_repo="owner/veil", state_dir=tmp_path / ".factory-state")
    gh = InMemoryGitHubControlPlane("owner/veil")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=cfg, github=gh, audit=audit, demo_mode=True)

    runtime.handle_pipeline_event(
        {
            "type": "run_started",
            "run_id": "run-ms-1",
            "issue_number": 63,
            "issue_title": "[Story] Google Drive Storage Driver",
            "branch_name": "factory/issue-63",
        }
    )
    runtime.handle_pipeline_event(
        {
            "type": "router_decision",
            "run_id": "run-ms-1",
            "issue_number": 63,
            "phase": "pre_build",
            "decision": {
                "route": "multi_step_local_build",
                "complexity_score": 68,
                "risk_level": "low",
                "frontier_tier": "none",
                "resolved_model": "",
                "resolved_effort": "",
                "consolidated_adversarial_security": False,
                "reasons": ["Multi-step fresh-context local Build (4 steps)"],
                "build_steps_count": 4,
            },
        }
    )
    runtime.handle_pipeline_event(
        {
            "type": "budget_updated",
            "run_id": "run-ms-1",
            "issue_number": 63,
            "max_tokens": 2_800_000,
            "base_max_tokens": 1_000_000,
            "build_step_count": 4,
        }
    )
    runtime.handle_pipeline_event(
        {
            "type": "build_step_started",
            "run_id": "run-ms-1",
            "issue_number": 63,
            "step_id": "step-2",
            "step_index": 2,
            "total_steps": 4,
            "title": "Mock server harness",
            "max_tokens": 2_800_000,
            "current_action": "Build step 2/4: Mock server harness",
            "build_steps": [
                {"step_id": "step-1", "title": "JSON helper", "index": 1, "total": 4, "status": "completed"},
                {"step_id": "step-2", "title": "Mock server harness", "index": 2, "total": 4, "status": "active"},
                {"step_id": "step-3", "title": "Drive client", "index": 3, "total": 4, "status": "pending"},
                {"step_id": "step-4", "title": "Conformance suite", "index": 4, "total": 4, "status": "pending"},
            ],
        }
    )

    active = runtime._active_run
    assert active is not None
    assert active["max_tokens"] == 2_800_000
    assert active["current_action"] == "Build step 2/4: Mock server harness"
    assert active["active_build_step"]["step_id"] == "step-2"
    assert len(active["build_steps"]) == 4
    assert active["build_steps"][0]["status"] == "completed"
    assert active["build_steps"][1]["status"] == "active"
    assert active["router_decisions"]["pre_build"]["route"] == "multi_step_local_build"
    assert active["router_decisions"]["pre_build"]["build_steps_count"] == 4


# ---------------------------------------------------------------------------
# 6. Step-Scaled Token Budget, Checkpoint Resumability, CI Auto-Merge & Labels
# ---------------------------------------------------------------------------


def test_step_scaled_token_budget_calculation_and_budget_guard() -> None:
    import pytest

    from vibefab.config import GuardrailsConfig
    from vibefab.models import TokenUsage
    from vibefab.safety import BudgetExceededError, CostBudgetTracker

    g = GuardrailsConfig(
        max_tokens_per_issue=1_000_000,
        tokens_per_additional_build_step=600_000,
        max_scaled_tokens_per_issue=5_000_000,
    )
    assert g.effective_max_tokens_for_steps(1) == 1_000_000
    assert g.effective_max_tokens_for_steps(2) == 1_600_000
    assert g.effective_max_tokens_for_steps(4) == 2_800_000
    # Hard safety ceiling clamps large step counts
    assert g.effective_max_tokens_for_steps(10) == 5_000_000

    # Disabling scaling with tokens_per_additional_build_step=0
    g_disabled = GuardrailsConfig(
        max_tokens_per_issue=1_000_000,
        tokens_per_additional_build_step=0,
        max_scaled_tokens_per_issue=5_000_000,
    )
    assert g_disabled.effective_max_tokens_for_steps(5) == 1_000_000

    # Unlimited base cap stays 0
    g_unlimited = GuardrailsConfig(max_tokens_per_issue=0)
    assert g_unlimited.effective_max_tokens_for_steps(4) == 0

    # CostBudgetTracker enforces the scaled cap and includes context in error message
    tracker = CostBudgetTracker(g)
    assert tracker.effective_max_tokens == 1_000_000
    assert tracker.configure_multi_step_budget(4) == 2_800_000
    assert tracker.build_step_count == 4

    # 1.8M uncached tokens exceeds base 1M, but is well within 4-step scaled 2.8M cap
    tracker.record(TokenUsage(prompt_tokens=1_500_000, completion_tokens=300_000))
    # Exceeding 2.8M raises BudgetExceededError mentioning scaled cap & step count
    with pytest.raises(BudgetExceededError, match=r"2800000.*scaled for 4 build steps"):
        tracker.record(TokenUsage(prompt_tokens=1_100_000, completion_tokens=0))


def test_checkpoint_trailer_detection_and_fail_closed_guards(tmp_path: Path) -> None:
    from vibefab.graph import (
        BUILD_STEP_TRAILER_PREFIX,
        _format_build_step_checkpoint_message,
        detect_checkpointed_build_steps,
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    subprocess.run(
        ["git", "checkout", "-b", "vibefab/issue-77"], cwd=repo, check=True, capture_output=True
    )

    msg1 = _format_build_step_checkpoint_message(1, 4, "step-1", "Types & helpers")
    assert f"{BUILD_STEP_TRAILER_PREFIX} step-1" in msg1
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", msg1], cwd=repo, check=True, capture_output=True)

    msg2 = _format_build_step_checkpoint_message(2, 4, "step-2", "Core logic")
    (repo / "b.py").write_text("B = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", msg2], cwd=repo, check=True, capture_output=True)

    expected = ["step-1", "step-2", "step-3", "step-4"]
    # Clean worktree with ordered prefix -> detects step-1 & step-2
    assert detect_checkpointed_build_steps(repo, "main", expected) == ["step-1", "step-2"]

    # Order mismatch -> fails closed
    assert detect_checkpointed_build_steps(repo, "main", ["step-2", "step-1", "step-3"]) == []

    # Dirty worktree -> fails closed
    (repo / "dirty.tmp").write_text("untracked\n", encoding="utf-8")
    assert detect_checkpointed_build_steps(repo, "main", expected) == []
    (repo / "dirty.tmp").unlink()

    # Interleaved non-checkpoint commit without trailer -> fails closed
    (repo / "manual.py").write_text("X = 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "manual tweak"], cwd=repo, check=True, capture_output=True
    )
    assert detect_checkpointed_build_steps(repo, "main", expected) == []


def test_multi_step_build_resumes_at_step_k_plus_1_from_branch_checkpoints(
    factory_config: FactoryConfig,
    tmp_path: Path,
) -> None:
    from vibefab.graph import _format_build_step_checkpoint_message
    from vibefab.issue_parser import branch_name_for_issue

    factory_config.router = RouterConfig(
        enabled=True,
        frontier_plan_enabled=False,
        multi_step_build_enabled=True,
        local_auto_merge_enabled=False,
    )
    factory_config.external_uat = ExternalUATConfig(enabled=False)

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = github.create_issue(
        number=55,
        title="Resume checkpointed multi-step driver",
        body=(
            "Implement helper, driver, and wiring.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] `step1.py` exists\n"
            "- [ ] `step2.py` exists\n"
            "- [ ] `step3.py` wires step1 and step2\n"
        ),
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    # Pre-seed the local issue branch with checkpointed step-1 & step-2 commits
    # (simulating a service restart/crash after steps 1 & 2 passed locally on the branch).
    branch_name = branch_name_for_issue(issue.number, issue.title)

    build_steps_invoked: list[str] = []
    events: list[dict[str, Any]] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], call_idx: int) -> LLMResponse:
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Implement step1, step2, and step3 wiring.",
                    "acceptance_criteria": [
                        "step1.py exists",
                        "step2.py exists",
                        "step3.py wires step1 and step2",
                    ],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "3-step plan",
                    "files_to_modify": ["step1.py", "step2.py", "step3.py", "test_step3.py"],
                    "test_plan": ["pytest -q"],
                    "build_steps": [
                        {
                            "step_id": "step-1",
                            "title": "Alpha helper",
                            "goal": "Create step1.py",
                            "files_to_modify": ["step1.py"],
                            "targeted_test_command": "pytest -q",
                            "estimated_loc": 50,
                        },
                        {
                            "step_id": "step-2",
                            "title": "Beta helper",
                            "goal": "Create step2.py",
                            "files_to_modify": ["step2.py"],
                            "targeted_test_command": "pytest -q",
                            "estimated_loc": 50,
                        },
                        {
                            "step_id": "step-3",
                            "title": "Wiring & tests",
                            "goal": "Create step3.py using alpha() and beta()",
                            "files_to_modify": ["step3.py", "test_step3.py"],
                            "targeted_test_command": "pytest -q test_step3.py",
                            "estimated_loc": 60,
                        },
                    ],
                }
            )
        if role == RoleName.BUILD:
            user_prompt = messages[1]["content"]
            if len(messages) == 2:
                build_steps_invoked.append(user_prompt)
                # Confirm Symbol Compass sees functions from resumed steps 1 & 2!
                assert "alpha" in user_prompt
                assert "beta" in user_prompt
                assert "Step 3/3" in user_prompt
                return LLMResponse(
                    content="Writing step3.py and test_step3.py",
                    tool_calls=[
                        ToolCallRequest(
                            id="tc-s3-1",
                            name="write_file",
                            arguments={
                                "path": "step3.py",
                                "content": (
                                    "from step1 import alpha\n"
                                    "from step2 import beta\n\n"
                                    "def total() -> int:\n"
                                    "    return alpha() + beta()\n"
                                ),
                            },
                        ),
                        ToolCallRequest(
                            id="tc-s3-2",
                            name="write_file",
                            arguments={
                                "path": "test_step3.py",
                                "content": (
                                    "from step3 import total\n\n"
                                    "def test_total() -> None:\n"
                                    "    assert total() == 42\n"
                                ),
                            },
                        ),
                    ],
                )
            return json_response(
                {
                    "summary": "Wired step3.py combining alpha() and beta().",
                    "files_changed": ["step3.py", "test_step3.py"],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "All tests pass."})
        if role == RoleName.CODE_REVIEW:
            return json_response({"decision": "approve", "summary": "LGTM."})
        if role == RoleName.ACCEPT:
            return json_response(
                {
                    "decision": "accept",
                    "summary": "All ACs met.",
                    "criteria_results": [
                        {
                            "criterion": "step3.py wires step1 and step2",
                            "passed": True,
                            "evidence": "test_step3.py",
                        }
                    ],
                }
            )
        raise AssertionError(f"Unexpected role {role}")

    orch, _ = _make_orchestrator(
        factory_config,
        github,
        ScriptedGateway(handler),
        on_event=events.append,
    )
    # Create local branch checkpoints in the workspace's base clone as an earlier interrupted run would
    seed_handle = orch.workspace.prepare_issue_workspace(
        issue_number=issue.number,
        branch_name=branch_name,
        base_branch="main",
        is_rework=False,
    )
    (seed_handle.worktree_path / "step1.py").write_text(
        "def alpha() -> int:\n    return 10\n", encoding="utf-8"
    )
    orch.workspace.commit_all(
        seed_handle,
        _format_build_step_checkpoint_message(1, 3, "step-1", "Alpha helper"),
    )
    (seed_handle.worktree_path / "step2.py").write_text(
        "def beta() -> int:\n    return 32\n", encoding="utf-8"
    )
    orch.workspace.commit_all(
        seed_handle,
        _format_build_step_checkpoint_message(2, 3, "step-2", "Beta helper"),
    )
    seed_handle.preserve_branch = True
    orch.workspace.cleanup_workspace(seed_handle)

    summary = orch.run_issue(issue.number)
    assert summary.final_status == StatusLabel.READY_FOR_MERGE.value

    # Only Step 3 was invoked in Build (Steps 1 & 2 were skipped via checkpoint trailers!)
    assert len(build_steps_invoked) == 1
    resumed_events = [e for e in events if e.get("type") == "build_step_resumed"]
    assert len(resumed_events) == 1
    assert resumed_events[0]["completed_step_ids"] == ["step-1", "step-2"]
    assert resumed_events[0]["next_step_index"] == 3

    # Verify pushed PR branch has 1 clean commit (no leaked wip(step-...) commits!)
    verify_clone = tmp_path / "verify-clone"
    assert factory_config.repo_clone_url is not None
    subprocess.run(
        ["git", "clone", "-b", branch_name, factory_config.repo_clone_url, str(verify_clone)],
        check=True,
        capture_output=True,
    )
    log_proc = subprocess.run(
        ["git", "log", "--format=%s", "origin/main..HEAD"],
        cwd=verify_clone,
        check=True,
        capture_output=True,
        text=True,
    )
    subjects = [s.strip() for s in log_proc.stdout.splitlines() if s.strip()]
    assert len(subjects) == 1
    assert subjects[0].startswith("feat: implement #55")
    assert not any(s.startswith("wip(step-") for s in subjects)


def test_local_auto_merge_ci_wait_pass_fail_and_timeout(tmp_path: Path) -> None:
    from vibefab.github_client import PRCheckItem, PRCIStatus
    from vibefab.models import PreMergeRouteDecision
    from vibefab.uat.executor import execute_local_auto_merge
    from vibefab.workspace.base import WorkspaceHandle

    class _StubWorkspace:
        def get_diff(self, handle: WorkspaceHandle, against_base: bool = True) -> str:
            del handle, against_base
            return "diff --git a/app.py b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"

    case_counter = [0]

    def _make_setup(wait_seconds: int = 30, poll_interval: int = 10) -> tuple[Any, ...]:
        case_counter[0] += 1
        run_id = f"run-ci-{case_counter[0]}"
        cfg = FactoryConfig(
            target_repo="owner/repo",
            state_dir=tmp_path / f"state-{case_counter[0]}",
            router=RouterConfig(
                enabled=True,
                local_auto_merge_enabled=True,
                local_auto_merge_ci_wait_seconds=wait_seconds,
                local_auto_merge_poll_interval_seconds=poll_interval,
            ),
            external_uat=ExternalUATConfig(enabled=True, auto_merge=True),
        )
        gh = InMemoryGitHubControlPlane("owner/repo")
        issue = gh.create_issue(
            number=10,
            title="Small fix",
            body="Clean fix",
            labels=[StatusLabel.READY_FOR_MERGE.value],
        )
        pr = gh.open_or_update_pr(
            head_branch="vibefab/issue-10-small-fix",
            base_branch="main",
            title="[Factory #10] Small fix",
            body="Closes #10",
        )
        audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
        audit.start_run(
            run_id=run_id,
            issue_number=10,
            issue_title="Small fix",
            is_rework=False,
            branch_name=pr.head_branch,
        )
        handle = WorkspaceHandle(
            issue_number=10,
            branch_name=pr.head_branch,
            base_branch="main",
            worktree_path=tmp_path,
            is_rework=False,
        )
        decision = PreMergeRouteDecision(
            route="local_auto_merge",
            complexity_score=10,
            risk_level="low",
            frontier_tier="none",
            diff_loc=2,
            changed_files_count=1,
            reasons=["Clean low-risk PR"],
        )
        return cfg, gh, audit, issue, pr, run_id, handle, decision

    # 1. Transient pending CI -> green -> merges cleanly
    cfg, gh, audit, issue, pr, run_id, handle, decision = _make_setup(
        wait_seconds=30, poll_interval=10
    )
    gh.set_pr_ci_status(
        pr.number,
        [
            PRCIStatus(
                head_sha="abc123",
                mergeable=True,
                mergeable_state="blocked",
                state="pending",
                pending_checks=[
                    PRCheckItem(name="pytest", state="pending", conclusion="in_progress")
                ],
            ),
            PRCIStatus(
                head_sha="abc123",
                mergeable=True,
                mergeable_state="clean",
                state="passed",
                checks=[PRCheckItem(name="pytest", state="passed", conclusion="success")],
            ),
        ],
    )
    now = [0.0]
    sleeps: list[float] = []

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    outcome_pass = execute_local_auto_merge(
        config=cfg,
        target_config=TargetRepoConfig(),
        github=gh,
        workspace=_StubWorkspace(),  # type: ignore[arg-type]
        handle=handle,
        audit=audit,
        issue=issue,
        metadata=parse_issue_metadata(issue),
        pr=pr,
        run_id=run_id,
        iteration=1,
        pre_merge_decision=decision,
        sleep_fn=_sleep,
        monotonic_fn=lambda: now[0],
    )
    assert outcome_pass.merged is True
    assert outcome_pass.local_auto_merged is True
    assert outcome_pass.final_status == StatusLabel.DONE
    assert sleeps == [10.0]

    # 2. Failed CI check -> do NOT merge, transition to status:changes-requested with check name & URL
    cfg, gh, audit, issue, pr, run_id, handle, decision = _make_setup(
        wait_seconds=30, poll_interval=10
    )
    gh.set_pr_ci_status(
        pr.number,
        [
            PRCIStatus(
                head_sha="def456",
                mergeable=True,
                mergeable_state="blocked",
                state="pending",
                pending_checks=[
                    PRCheckItem(name="cargo-clippy", state="pending", conclusion="in_progress")
                ],
            ),
            PRCIStatus(
                head_sha="def456",
                mergeable=True,
                mergeable_state="unstable",
                state="failed",
                failing_checks=[
                    PRCheckItem(
                        name="cargo-clippy",
                        state="failed",
                        conclusion="failure",
                        details_url="https://github.com/owner/repo/actions/runs/999",
                    )
                ],
            ),
        ],
    )
    now = [0.0]
    outcome_fail = execute_local_auto_merge(
        config=cfg,
        target_config=TargetRepoConfig(),
        github=gh,
        workspace=_StubWorkspace(),  # type: ignore[arg-type]
        handle=handle,
        audit=audit,
        issue=issue,
        metadata=parse_issue_metadata(issue),
        pr=pr,
        run_id=run_id,
        iteration=1,
        pre_merge_decision=decision,
        sleep_fn=lambda s: now.__setitem__(0, now[0] + s),
        monotonic_fn=lambda: now[0],
    )
    assert outcome_fail.merged is False
    assert outcome_fail.final_status == StatusLabel.CHANGES_REQUESTED
    assert outcome_fail.decision == "request_changes"
    assert gh._prs[pr.number].state == "open"
    assert StatusLabel.CHANGES_REQUESTED.value in gh.get_issue(issue.number).labels
    pr_comments = gh._prs[pr.number].comments
    assert any("cargo-clippy" in c.body and "actions/runs/999" in c.body for c in pr_comments)

    # 3. Still pending after timeout -> leave cleanly in status:ready-for-merge (non-failing)
    cfg, gh, audit, issue, pr, run_id, handle, decision = _make_setup(
        wait_seconds=25, poll_interval=10
    )
    gh.set_pr_ci_status(
        pr.number,
        PRCIStatus(
            head_sha="ghi789",
            mergeable=None,
            mergeable_state="unknown",
            state="pending",
            pending_checks=[PRCheckItem(name="slow-e2e", state="pending", conclusion="queued")],
        ),
    )
    now = [0.0]
    timeout_sleeps: list[float] = []

    def _sleep_timeout(sec: float) -> None:
        timeout_sleeps.append(sec)
        now[0] += sec

    outcome_timeout = execute_local_auto_merge(
        config=cfg,
        target_config=TargetRepoConfig(),
        github=gh,
        workspace=_StubWorkspace(),  # type: ignore[arg-type]
        handle=handle,
        audit=audit,
        issue=issue,
        metadata=parse_issue_metadata(issue),
        pr=pr,
        run_id=run_id,
        iteration=1,
        pre_merge_decision=decision,
        sleep_fn=_sleep_timeout,
        monotonic_fn=lambda: now[0],
    )
    assert outcome_timeout.merged is False
    assert outcome_timeout.final_status == StatusLabel.READY_FOR_MERGE
    assert outcome_timeout.decision == "pending_ci"
    assert gh._prs[pr.number].state == "open"
    assert StatusLabel.READY_FOR_MERGE.value in gh.get_issue(issue.number).labels
    assert timeout_sleeps == [10.0, 10.0, 5.0]


def test_greenfield_label_bootstrap_cli_and_repo_switch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from typer.testing import CliRunner

    from vibefab.cli import app
    from vibefab.github_client import (
        default_vibefab_label_specs,
        ensure_default_labels_best_effort,
    )

    specs = default_vibefab_label_specs()
    expected_labels = {
        "status:ready",
        "status:backlog",
        "status:in-progress",
        "status:changes-requested",
        "status:ready-for-merge",
        "status:blocked",
        "status:needs-human",
        "status:needs-rescope",
        "status:done",
        "priority:P0",
        "priority:P1",
        "priority:P2",
        "priority:P3",
        "story",
        "epic",
    }
    assert expected_labels.issubset(set(specs.keys()))

    # Idempotent ensure_labels on InMemoryGitHubControlPlane
    gh = InMemoryGitHubControlPlane("owner/greenfield")
    created_first = gh.ensure_labels(specs)
    assert set(created_first) == set(specs.keys())
    created_second = gh.ensure_labels(specs)
    assert created_second == []

    # Best-effort helper never raises on read-only / permission errors
    class _ReadOnlyGitHub:
        repo = "owner/readonly"

        def ensure_labels(self, _specs: dict[str, tuple[str, str]]) -> list[str]:
            raise PermissionError("403 Resource not accessible by integration")

    assert ensure_default_labels_best_effort(_ReadOnlyGitHub()) == []

    # CLI `vibefab init-labels` idempotency
    cli_gh = InMemoryGitHubControlPlane("owner/greenfield")

    class _FakeOrch:
        def __init__(self, _cfg: Any) -> None:
            self.github = cli_gh

    monkeypatch.setattr(
        "vibefab.cli._load_config", lambda _p: FactoryConfig(target_repo="owner/greenfield")
    )
    monkeypatch.setattr("vibefab.cli.FactoryOrchestrator", _FakeOrch)
    runner = CliRunner()
    res1 = runner.invoke(app, ["init-labels"])
    assert res1.exit_code == 0
    assert "Created labels:" in res1.output
    assert expected_labels.issubset(set(cli_gh.labels.keys()))

    res2 = runner.invoke(app, ["init-labels"])
    assert res2.exit_code == 0
    assert "already exist" in res2.output

    # UI runtime switch_repo automatically bootstraps missing labels best-effort
    cfg = FactoryConfig(target_repo="owner/old", state_dir=tmp_path / ".vibefab-state")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    switched_gh = InMemoryGitHubControlPlane("owner/new-repo")
    runtime = FactoryRuntimeManager(
        config=cfg,
        github=InMemoryGitHubControlPlane("owner/old"),
        audit=audit,
        demo_mode=False,
    )
    monkeypatch.setattr(
        FactoryRuntimeManager,
        "github",
        property(lambda _self: switched_gh),
    )
    runtime.switch_repo("owner/new-repo", default_branch="main")
    assert expected_labels.issubset(set(switched_gh.labels.keys()))


def test_rework_trailing_step_checkpoint_detection_and_partial_squash(tmp_path: Path) -> None:
    """On a PR rework branch with an existing PR commit, detect only the trailing step checkpoints
    and squash ONLY those trailing wip(step-...) commits without touching the prior PR commit."""
    from vibefab.graph import (
        _format_build_step_checkpoint_message,
        _squash_local_step_checkpoints,
        detect_checkpointed_build_steps,
    )

    repo = tmp_path / "repo-rework"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Initial PR commit pushed previously
    subprocess.run(
        ["git", "checkout", "-b", "vibefab/issue-47"], cwd=repo, check=True, capture_output=True
    )
    (repo / "initial.py").write_text("INIT = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: implement #47 - KeyVaultStore"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    # Rework step 1 & step 2 checkpoints on top of initial PR commit
    (repo / "fix1.py").write_text("FIX1 = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "commit",
            "-m",
            _format_build_step_checkpoint_message(1, 3, "rework-1", "Schema & types"),
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "fix2.py").write_text("FIX2 = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "commit",
            "-m",
            _format_build_step_checkpoint_message(2, 3, "rework-2", "Dual backends"),
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    expected = ["rework-1", "rework-2", "rework-3"]
    assert detect_checkpointed_build_steps(repo, "main", expected) == ["rework-1", "rework-2"]

    # Squashing trailing step commits on rework preserves the initial PR commit untouched
    assert _squash_local_step_checkpoints(repo, "main", only_trailing_step_commits=True) is True
    subprocess.run(
        ["git", "commit", "-m", "fix: address review feedback for #47"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    log_proc = subprocess.run(
        ["git", "log", "--format=%s", "main..HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subjects = [s.strip() for s in log_proc.stdout.splitlines() if s.strip()]
    assert subjects == [
        "fix: address review feedback for #47",
        "feat: implement #47 - KeyVaultStore",
    ]


def test_multi_step_rework_runs_focused_steps_preserves_pr_history_and_merges(
    factory_config: FactoryConfig,
    tmp_path: Path,
) -> None:
    """End-to-end: a PR in status:changes-requested with a 2-step rework plan executes each step
    in a fresh local context, delivers Merge feedback to both steps, squashes only the rework
    checkpoints on top of the PR's initial commit, and merges cleanly."""
    from vibefab.issue_parser import branch_name_for_issue
    from vibefab.uat import MockExternalUATProvider
    from vibefab.uat.base import ExternalUATRequest
    from vibefab.uat.models import UAT_COMMENT_MARKER, UAT_REJECTION_MARKER, ExternalUATVerdict

    factory_config.guardrails.skip_qa_llm_when_deterministic_passes = True
    factory_config.router = RouterConfig(
        enabled=True,
        frontier_plan_enabled=False,
        multi_step_build_enabled=True,
        skip_local_reviews_on_merge_rework=True,
        escalate_to_frontier_after_merge_rejections=2,
        local_auto_merge_enabled=False,
    )
    factory_config.external_uat = ExternalUATConfig(
        enabled=True,
        run_inline=True,
        auto_merge=True,
        provider="mock",
        max_uat_rounds=3,
    )

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        number=47,
        title="Add math helpers",
        body="Add `subtract` and `multiply` helpers with tests.",
        labels=[StatusLabel.CHANGES_REQUESTED.value, "priority:P0"],
    )
    branch_name = branch_name_for_issue(issue.number, issue.title)

    # Seed the initial PR commit on origin/<branch_name>
    seed_orch = FactoryOrchestrator(factory_config, github=gh, gateway=ScriptedGateway(lambda *_: json_response({})))
    seed_handle = seed_orch.workspace.prepare_issue_workspace(
        issue_number=issue.number,
        branch_name=branch_name,
        base_branch="main",
        is_rework=False,
    )
    (seed_handle.worktree_path / "calculator.py").write_text(
        "# initial pr v1\ndef add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    assert seed_orch.workspace.commit_all(seed_handle, "feat: implement #47 - Add math helpers")
    seed_orch.workspace.push_branch(seed_handle)
    seed_orch.workspace.cleanup_workspace(seed_handle)

    pr = gh.open_or_update_pr(
        head_branch=branch_name,
        base_branch="main",
        title="[Factory #47] Add math helpers",
        body="Initial PR",
    )
    gh.add_pr_comment(
        pr.number,
        (
            f"{UAT_COMMENT_MARKER}\n{UAT_REJECTION_MARKER}\n"
            "#### Summary\nFix REWORK_FINDING_ALPHA in calculator.py and REWORK_FINDING_BETA in tests."
        ),
    )

    build_prompts: list[str] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Address Merge findings in 2 sequential steps",
                    "files_to_modify": ["calculator.py", "test_rework_ops.py"],
                    "test_plan": ["pytest -q"],
                    "build_steps": [
                        {
                            "step_id": "rework-1",
                            "title": "Fix calculator helpers",
                            "goal": "Implement subtract and multiply per REWORK_FINDING_ALPHA",
                            "files_to_modify": ["calculator.py"],
                            "targeted_test_command": "pytest -q",
                            "estimated_loc": 40,
                        },
                        {
                            "step_id": "rework-2",
                            "title": "Add rework tests",
                            "goal": "Cover subtract and multiply per REWORK_FINDING_BETA",
                            "files_to_modify": ["test_rework_ops.py"],
                            "targeted_test_command": "pytest -q",
                            "estimated_loc": 40,
                        },
                    ],
                }
            )
        if role == RoleName.BUILD:
            user_text = str(messages[1].get("content", ""))
            if len(messages) == 2:
                build_prompts.append(user_text)
                if "### Active Step: ▶ `rework-1`" in user_text:
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="rw_s1",
                                name="write_file",
                                arguments={
                                    "path": "calculator.py",
                                    "content": (
                                        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                                        "def subtract(a: int, b: int) -> int:\n    return a - b\n\n"
                                        "def multiply(a: int, b: int) -> int:\n    return a * b\n"
                                    ),
                                },
                            )
                        ]
                    )
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="rw_s2",
                            name="write_file",
                            arguments={
                                "path": "test_rework_ops.py",
                                "content": (
                                    "from calculator import add, multiply, subtract\n\n"
                                    "def test_ops() -> None:\n"
                                    "    assert add(1, 2) == 3\n"
                                    "    assert subtract(5, 2) == 3\n"
                                    "    assert multiply(3, 4) == 12\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response({"summary": "step done", "files_changed": []})
        raise AssertionError(f"Unexpected role on Fast Multi-Step Rework Track: {role}")

    def uat_handler(req: ExternalUATRequest) -> ExternalUATVerdict:
        return ExternalUATVerdict(decision="approve", summary="All rework findings verified")

    orch = FactoryOrchestrator(
        factory_config,
        github=gh,
        gateway=ScriptedGateway(handler),
        uat_provider=MockExternalUATProvider(handler=uat_handler),
    )
    summary = orch.run_issue(issue.number)
    assert summary.final_status == StatusLabel.DONE
    assert summary.router_decisions is not None
    assert summary.router_decisions.pre_build is not None
    assert summary.router_decisions.pre_build.route == "multi_step_local_build"
    assert len(build_prompts) == 2
    assert "REWORK_FINDING_ALPHA" in build_prompts[0]
    assert "REWORK_FINDING_BETA" in build_prompts[1]

    # Verify pushed PR branch has 2 clean commits (initial PR commit + 1 squashed rework commit, no wip(step-...))
    verify_clone = tmp_path / "verify-rework-clone"
    assert factory_config.repo_clone_url is not None
    subprocess.run(
        ["git", "clone", "-b", branch_name, factory_config.repo_clone_url, str(verify_clone)],
        check=True,
        capture_output=True,
    )
    log_proc = subprocess.run(
        ["git", "log", "--format=%s", "origin/main..HEAD"],
        cwd=verify_clone,
        check=True,
        capture_output=True,
        text=True,
    )
    subjects = [s.strip() for s in log_proc.stdout.splitlines() if s.strip()]
    assert subjects == [
        "fix: address review feedback for #47",
        "feat: implement #47 - Add math helpers",
    ]


def test_multi_step_build_rejects_zero_edit_step_and_retries_json_parse_failure(
    factory_config: FactoryConfig,
) -> None:
    """Step 2 with 0 edits must not exit green off Step 1's files, and a DeveloperOutput
    JSON parse failure on Step 2 must retry Step 2 in a fresh context instead of escalating."""
    factory_config.router.enabled = True
    factory_config.router.multi_step_build_enabled = True
    factory_config.router.frontier_plan_enabled = False
    factory_config.router.local_auto_merge_enabled = False
    factory_config.guardrails.max_build_retries_per_step = 3
    factory_config.fallback.enabled = False

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="[Story] Two-step calculator expansion",
        body="Add multiply in step 1 and divide in step 2.",
        labels=[StatusLabel.READY.value, "story", "priority:P1"],
    )

    step1_calls = 0
    step2_attempts = 0
    saw_active_step_zero_edit_nudge = False

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal step1_calls, step2_attempts, saw_active_step_zero_edit_nudge
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Clear two-step story",
                    "acceptance_criteria": ["multiply works", "divide works"],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Two focused steps",
                    "files_to_modify": ["calculator.py", "extra_ops.py"],
                    "test_plan": ["pytest -q"],
                    "build_steps": [
                        {
                            "step_id": "step-1-mul",
                            "title": "Add multiply",
                            "goal": "Add multiply to calculator.py",
                            "files_to_modify": ["calculator.py"],
                            "targeted_test_command": "pytest -q",
                            "estimated_loc": 30,
                        },
                        {
                            "step_id": "step-2-div",
                            "title": "Add extra_ops",
                            "goal": "Add safe_div to extra_ops.py",
                            "files_to_modify": ["extra_ops.py"],
                            "targeted_test_command": "pytest -q",
                            "estimated_loc": 30,
                        },
                    ],
                }
            )
        if role == RoleName.BUILD:
            user_text = str(messages[1].get("content", ""))
            if "### Active Step: ▶ `step-1-mul`" in user_text:
                if len(messages) == 2:
                    step1_calls += 1
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="s1_edit",
                                name="write_file",
                                arguments={
                                    "path": "calculator.py",
                                    "content": (
                                        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                                        "def multiply(a: int, b: int) -> int:\n    return a * b\n"
                                    ),
                                },
                            )
                        ]
                    )
                return json_response({"summary": "step 1 done", "files_changed": ["calculator.py"]})

            if "### Active Step: ▶ `step-2-div`" in user_text:
                if len(messages) == 2:
                    step2_attempts += 1
                if step2_attempts == 1:
                    # Attempt 1: tries to finish with 0 edits in Step 2 (even though Step 1 modified
                    # calculator.py!). Completion gate must nudge about `step-2-div`; then model
                    # returns empty content (triggering StructuredOutputParseError on repair).
                    if any(
                        "[No Changes Applied]" in str(m.get("content", ""))
                        and "step-2-div" in str(m.get("content", ""))
                        for m in messages
                    ):
                        saw_active_step_zero_edit_nudge = True
                        return LLMResponse(content="")
                    if any("could not be parsed" in str(m.get("content", "")) for m in messages):
                        return LLMResponse(content="")
                    # Emit a JSON-like payload without editing any files so it reaches _completion_gate.
                    return json_response({"summary": "premature finish", "files_changed": []})

                # Attempt 2 (fresh-context retry of Step 2): writes extra_ops.py cleanly!
                if len(messages) == 2:
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="s2_edit",
                                name="write_file",
                                arguments={
                                    "path": "extra_ops.py",
                                    "content": (
                                        "def safe_div(a: float, b: float) -> float:\n"
                                        "    if b == 0:\n"
                                        "        raise ZeroDivisionError('division by zero')\n"
                                        "    return a / b\n"
                                    ),
                                },
                            )
                        ]
                    )
                return json_response({"summary": "step 2 done", "files_changed": ["extra_ops.py"]})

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
    assert step1_calls == 1, "Step 1 checkpoint should be preserved and not re-run"
    assert step2_attempts == 2, "Step 2 should recover via fresh-context retry after parse failure"
    assert saw_active_step_zero_edit_nudge is True
