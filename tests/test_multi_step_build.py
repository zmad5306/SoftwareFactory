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
    assert any("frontier_plan_min_estimated_loc" in r for r in plan_dec.reasons)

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
    assert any("local_max_files" in r for r in hints_dec.reasons)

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

    # H. Rework pass with build_steps -> local_build (targeted single-pass rework)
    rework_dec = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=large_driver_issue,
        metadata=parse_issue_metadata(large_driver_issue),
        architect_output=cohesive_plan,
        is_rework=True,
    )
    assert rework_dec.route == "local_build"

    # I. Pre-Merge still protects large multi-step PRs (>500 diff LOC -> consolidated Frontier Merge)
    big_diff = "diff --git a/gdrive.rs b/gdrive.rs\n@@ -0,0 +1,650 @@\n" + "\n".join(
        f"+let line_{i} = {i};" for i in range(650)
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
    assert pre_merge.diff_loc == 650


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
            "type": "build_step_started",
            "run_id": "run-ms-1",
            "issue_number": 63,
            "step_id": "step-2",
            "step_index": 2,
            "total_steps": 4,
            "title": "Mock server harness",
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
    assert active["current_action"] == "Build step 2/4: Mock server harness"
    assert active["active_build_step"]["step_id"] == "step-2"
    assert len(active["build_steps"]) == 4
    assert active["build_steps"][0]["status"] == "completed"
    assert active["build_steps"][1]["status"] == "active"
    assert active["router_decisions"]["pre_build"]["route"] == "multi_step_local_build"
    assert active["router_decisions"]["pre_build"]["build_steps_count"] == 4
