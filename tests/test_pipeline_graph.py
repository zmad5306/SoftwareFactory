"""End-to-end LangGraph 6-role pipeline integration tests with real git worktrees and pytest."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response, push_main_commit

from vibefab.config import FactoryConfig
from vibefab.github_client import STATUS_COMMENT_MARKER, InMemoryGitHubControlPlane
from vibefab.llm import LLMResponse, ToolCallRequest
from vibefab.models import RoleName, StatusLabel, TokenUsage
from vibefab.orchestrator import FactoryOrchestrator


def _ok_po() -> LLMResponse:
    return json_response(
        {
            "decision": "proceed",
            "summary": "Implement multiply(a, b) with unit tests.",
            "acceptance_criteria": [
                "calculator.py exports multiply(a, b) returning a * b",
                "test_calculator.py verifies multiply with positive, zero, and negative values",
            ],
            "out_of_scope": ["Division"],
            "blocked_reason": "",
            "missing_prerequisites": [],
        }
    )


def _ok_architect(conflict_strategy: str = "") -> LLMResponse:
    return json_response(
        {
            "decision": "proceed",
            "plan_summary": "Add multiply to calculator.py and unit tests in test_calculator.py.",
            "files_to_modify": ["calculator.py", "test_calculator.py"],
            "test_plan": ["pytest -q passes all calculator tests"],
            "conflict_resolution_strategy": conflict_strategy,
            "blocked_reason": "",
            "missing_prerequisites": [],
        }
    )


def _ok_review() -> LLMResponse:
    return json_response(
        {
            "decision": "approve",
            "summary": "Clean implementation with complete test coverage.",
            "findings": [],
        }
    )


def _ok_qa() -> LLMResponse:
    return json_response(
        {
            "decision": "pass",
            "summary": "All deterministic pytest checks passed.",
            "failures": [],
            "notes": "",
        }
    )


def _ok_uat() -> LLMResponse:
    return json_response(
        {
            "decision": "accept",
            "summary": "Every acceptance criterion is satisfied and verified by tests.",
            "criteria_results": [
                {
                    "criterion": "calculator.py exports multiply(a, b) returning a * b",
                    "passed": True,
                    "evidence": "Implemented in calculator.py",
                },
                {
                    "criterion": "test_calculator.py verifies multiply",
                    "passed": True,
                    "evidence": "pytest -q passed",
                },
            ],
            "feedback": "",
        }
    )


def test_full_six_role_happy_path_and_audit_trail(factory_config: FactoryConfig) -> None:
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Add multiply function",
        labels=[StatusLabel.READY.value, "priority:P1"],
        body=(
            "## Summary\nAdd multiply(a, b) to calculator.py.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] calculator.py exports multiply(a, b)\n"
            "- [ ] test_calculator.py tests multiply\n"
        ),
    )

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            if idx == 0:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="dev_1",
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
                            id="dev_2",
                            name="write_file",
                            arguments={
                                "path": "test_calculator.py",
                                "content": (
                                    "from calculator import add, multiply\n\n\n"
                                    "def test_add() -> None:\n"
                                    "    assert add(2, 3) == 5\n\n\n"
                                    "def test_multiply() -> None:\n"
                                    "    assert multiply(3, 4) == 12\n"
                                    "    assert multiply(0, 9) == 0\n"
                                    "    assert multiply(-2, 5) == -10\n"
                                ),
                            },
                        ),
                    ],
                    usage=TokenUsage(
                        prompt_tokens=100, completion_tokens=80, estimated_cost_usd=0.001
                    ),
                )
            return json_response(
                {
                    "summary": "Implemented multiply and unit tests.",
                    "files_changed": ["calculator.py", "test_calculator.py"],
                    "conflicts_resolved": False,
                    "local_checks_passed": True,
                    "notes": "",
                }
            )
        if role == RoleName.CODE_REVIEWER:
            return _ok_review()
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        return _ok_uat()

    gateway = ScriptedGateway(handler)
    captured_events: list[dict[str, Any]] = []
    orchestrator = FactoryOrchestrator(
        factory_config, github=github, gateway=gateway, on_event=captured_events.append
    )
    summary = orchestrator.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_UAT
    assert summary.pr_number == 100
    assert summary.rework_cycles == 0

    publish_started = [
        e for e in captured_events if e.get("type") == "stage_started" and e.get("stage") == "publish"
    ]
    publish_completed = [
        e for e in captured_events if e.get("type") == "stage_completed" and e.get("stage") == "publish"
    ]
    assert len(publish_started) == 1
    assert len(publish_completed) == 1
    assert publish_completed[0]["decision"] == "published"
    assert publish_completed[0]["model"] == "deterministic-publish"
    assert publish_completed[0]["pr_number"] == 100
    assert bool(publish_completed[0]["pr_url"])

    # Verify GitHub state: label transitioned, 1 updating status comment, structured PR body.
    issue = github.get_issue(1)
    assert issue.has_label(StatusLabel.READY_FOR_MERGE.value)
    status_comments = [c for c in issue.comments if STATUS_COMMENT_MARKER in c.body]
    assert len(status_comments) == 1
    assert "ready-for-merge" in status_comments[0].body

    pr = github.find_open_pr_for_issue(1)
    assert pr is not None
    assert "Closes #1" in pr.body
    assert "## Test Verification" in pr.body
    assert "PASS" in pr.body
    assert "## Review (Fresh Context)" in pr.body
    assert "## Accept Checklist" in pr.body

    # Verify QA pre-review gate ran BEFORE Code Reviewer, and only Code Reviewer ran for plain Python.
    executed_roles = [r for r, _ in gateway.calls]
    assert executed_roles[0] == RoleName.PRODUCT_OWNER
    assert executed_roles.index(RoleName.QA_TESTER) < executed_roles.index(RoleName.CODE_REVIEWER)
    assert RoleName.SECURITY_REVIEWER not in executed_roles
    assert RoleName.UX_UI_REVIEWER not in executed_roles
    assert executed_roles[-1] == RoleName.INTERNAL_UAT

    runs = orchestrator.audit.list_runs()
    assert len(runs) == 1
    assert runs[0].final_status == StatusLabel.READY_FOR_UAT
    events = orchestrator.audit.get_role_events(summary.run_id)
    assert len(events) == 6
    assert factory_config.checkpoint_db_path.is_file()


def test_out_of_order_detection_marks_blocked_and_moves_on(factory_config: FactoryConfig) -> None:
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Add OAuth refresh endpoint",
        labels=[StatusLabel.READY.value, "priority:P0"],
        body="Assumes AuthService already exists.",
    )
    github.create_issue(
        title="Add simple health helper",
        labels=[StatusLabel.READY.value, "priority:P2"],
        body="Simple standalone task.",
    )

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return json_response(
                {
                    "decision": "blocked",
                    "plan_summary": "",
                    "files_to_modify": [],
                    "test_plan": [],
                    "conflict_resolution_strategy": "",
                    "blocked_reason": "AuthService does not exist in main branch yet.",
                    "missing_prerequisites": ["Implement core AuthService module"],
                }
            )
        raise AssertionError(f"Should not reach {role} when Architect blocks issue")

    orchestrator = FactoryOrchestrator(
        factory_config, github=github, gateway=ScriptedGateway(handler)
    )
    summary = orchestrator.run_next()

    assert summary is not None
    assert summary.issue_number == 1
    assert summary.final_status == StatusLabel.BLOCKED
    assert github.get_issue(1).has_label(StatusLabel.BLOCKED.value)
    assert github.find_open_pr_for_issue(1) is None

    # Next scheduled item is now Issue #2!
    snap = orchestrator.queue_status()
    assert snap.blocked == [1]
    assert [w.issue.number for w in snap.ready_eligible] == [2]


def test_qa_deterministic_failure_short_circuits_before_reviewers_then_passes(
    factory_config: FactoryConfig,
) -> None:
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Add multiply with bug on first attempt",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    dev_attempts = 0
    reviewer_calls = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal dev_attempts, reviewer_calls
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            # Attempt 0 writes buggy multiply; Attempt 1 fixes it after QA pre-review gate fails!
            is_tool_turn = not any(m.get("role") == "tool" for m in messages)
            if is_tool_turn:
                buggy = dev_attempts == 0
                dev_attempts += 1
                impl = "return a + b" if buggy else "return a * b"
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"dev_write_{dev_attempts}",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n\n\n"
                                    "def multiply(a: int, b: int) -> int:\n"
                                    f"    {impl}\n"
                                ),
                            },
                        ),
                        ToolCallRequest(
                            id=f"dev_test_{dev_attempts}",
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
                    ]
                )
            return json_response(
                {
                    "summary": "Updated multiply implementation",
                    "files_changed": ["calculator.py", "test_calculator.py"],
                    "conflicts_resolved": False,
                    "local_checks_passed": True,
                    "notes": "",
                }
            )
        if role == RoleName.CODE_REVIEWER:
            reviewer_calls += 1
            return _ok_review()
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        return _ok_uat()

    gw = ScriptedGateway(handler)
    orchestrator = FactoryOrchestrator(factory_config, github=github, gateway=gw)
    summary = orchestrator.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_UAT
    # Developer caught and retried its own local failure before QA -> 0 formal QA rework cycles!
    assert summary.rework_cycles == 0
    assert dev_attempts == 2
    # Code Reviewer must only run ONCE (after the build/test gate passed on attempt 2)!
    assert reviewer_calls == 1
    # QA LLM itself must also only run ONCE (short-circuited on deterministic failure in attempt 1)!
    assert sum(1 for r, _ in gw.calls if r == RoleName.QA_TESTER) == 1


def test_max_rework_cycles_and_budget_cap_escalate_to_needs_human(
    factory_config: FactoryConfig,
) -> None:
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Persistently rejected issue",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    dev_attempts = 0

    def always_reject_handler(
        role: RoleName, messages: list[dict[str, Any]], idx: int
    ) -> LLMResponse:
        nonlocal dev_attempts
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            if len(messages) == 2:
                dev_attempts += 1
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"rej_edit_{dev_attempts}",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    f"# attempt {dev_attempts}\n"
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response({"summary": "attempted fix", "files_changed": ["calculator.py"]})
        if role == RoleName.CODE_REVIEWER:
            return json_response(
                {
                    "decision": "reject",
                    "summary": "Still missing required validation.",
                    "findings": [
                        {
                            "severity": "critical",
                            "file": "calculator.py",
                            "line": 1,
                            "message": "Missing edge case",
                            "suggestion": "Handle edge case",
                        }
                    ],
                }
            )
        return _ok_qa()

    orchestrator = FactoryOrchestrator(
        factory_config,
        github=github,
        gateway=ScriptedGateway(always_reject_handler),
    )
    summary = orchestrator.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.NEEDS_HUMAN
    assert summary.rework_cycles == 4  # 3 retries allowed -> 4th rejection trips cap
    assert github.get_issue(1).has_label(StatusLabel.NEEDS_HUMAN.value)
    assert github.find_open_pr_for_issue(1) is None

    # Test strict cost cap escalation on issue #2.
    factory_config.guardrails.max_cost_usd_per_issue = 0.005
    github.create_issue(
        title="Expensive issue",
        labels=[StatusLabel.READY.value, "priority:P0"],
    )

    def expensive_handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        return json_response({"decision": "proceed", "summary": "costly"}, tokens=500, cost=0.02)

    orchestrator_budget = FactoryOrchestrator(
        factory_config,
        github=github,
        gateway=ScriptedGateway(expensive_handler),
    )
    budget_summary = orchestrator_budget.run_next()
    assert budget_summary is not None
    assert budget_summary.issue_number == 2
    assert budget_summary.final_status == StatusLabel.NEEDS_HUMAN
    assert "Cost cap exceeded" in budget_summary.reason


def test_changes_requested_reenters_architect_and_resolves_merge_conflicts_autonomously(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    _, seed = disposable_repo
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Add multiply function",
        labels=[StatusLabel.READY.value, "priority:P2"],
        body="## Acceptance Criteria\n- [ ] Export multiply(a, b)\n",
    )

    # Pass 1: Ship initial PR for Issue #1.
    def pass1_handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            if idx == 0:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="p1_1",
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
                            id="p1_2",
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
                    ]
                )
            return json_response(
                {
                    "summary": "Implemented multiply",
                    "files_changed": ["calculator.py", "test_calculator.py"],
                    "conflicts_resolved": False,
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.CODE_REVIEWER:
            return _ok_review()
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        return _ok_uat()

    orch1 = FactoryOrchestrator(
        factory_config, github=github, gateway=ScriptedGateway(pass1_handler)
    )
    res1 = orch1.run_next()
    assert res1 is not None
    assert res1.final_status == StatusLabel.READY_FOR_UAT
    assert res1.pr_number == 100

    # Meanwhile, another feature lands on main creating a guaranteed conflict in calculator.py!
    push_main_commit(
        seed,
        {
            "calculator.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n\n\n"
                "def subtract(a: int, b: int) -> int:\n"
                "    return a - b\n"
            ),
            "test_calculator.py": (
                "from calculator import add, subtract\n\n\n"
                "def test_add() -> None:\n"
                "    assert add(2, 3) == 5\n\n\n"
                "def test_subtract() -> None:\n"
                "    assert subtract(5, 2) == 3\n"
            ),
        },
        message="feat: add subtract on main",
    )

    # Also add a P0 ready issue to prove changes-requested preempts it!
    github.create_issue(
        title="Other urgent feature",
        labels=[StatusLabel.READY.value, "priority:P0"],
    )

    # Out-of-band reviewer requests changes on PR #100 and flips label to changes-requested.
    github.add_pr_comment(
        100,
        body="Please add a docstring to multiply() and ensure negative inputs are tested.",
        author="upstream-reviewer",
    )
    github.set_status_label(1, StatusLabel.CHANGES_REQUESTED)

    saw_conflict_in_resolver = False
    saw_conflict_in_architect = False
    saw_external_feedback_in_architect = False

    def pass2_handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal saw_conflict_in_resolver, saw_conflict_in_architect, saw_external_feedback_in_architect
        if role == RoleName.PRODUCT_OWNER:
            raise AssertionError("Rework must skip Product Owner!")
        if role == RoleName.ARCHITECT:
            prompt_text = messages[-1]["content"]
            saw_conflict_in_architect = "<<<<<<<" in prompt_text
            saw_external_feedback_in_architect = "docstring to multiply" in prompt_text
            return _ok_architect(
                conflict_strategy=""
            )
        if role == RoleName.DEVELOPER:
            prompt_text = str(messages[1].get("content", "")) if len(messages) > 1 else ""
            if "Merge Conflict Resolution" in prompt_text:
                if "calculator.py" in prompt_text and "<<<<<<<" in prompt_text:
                    saw_conflict_in_resolver = True
                if len(messages) == 2:
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="p2_resolve_1",
                                name="write_file",
                                arguments={
                                    "path": "calculator.py",
                                    "content": (
                                        "def add(a: int, b: int) -> int:\n"
                                        "    return a + b\n\n\n"
                                        "def subtract(a: int, b: int) -> int:\n"
                                        "    return a - b\n\n\n"
                                        "def multiply(a: int, b: int) -> int:\n"
                                        "    return a * b\n"
                                    ),
                                },
                            ),
                            ToolCallRequest(
                                id="p2_resolve_2",
                                name="write_file",
                                arguments={
                                    "path": "test_calculator.py",
                                    "content": (
                                        "from calculator import add, multiply, subtract\n\n\n"
                                        "def test_add() -> None:\n"
                                        "    assert add(2, 3) == 5\n\n\n"
                                        "def test_subtract() -> None:\n"
                                        "    assert subtract(5, 2) == 3\n\n\n"
                                        "def test_multiply() -> None:\n"
                                        "    assert multiply(3, 4) == 12\n"
                                    ),
                                },
                            ),
                        ]
                    )
                return json_response(
                    {
                        "summary": "Resolved merge conflicts with main.",
                        "files_changed": ["calculator.py", "test_calculator.py"],
                        "conflicts_resolved": True,
                        "local_checks_passed": True,
                    }
                )
            if len(messages) == 2:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="p2_1",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n\n\n"
                                    "def subtract(a: int, b: int) -> int:\n"
                                    "    return a - b\n\n\n"
                                    "def multiply(a: int, b: int) -> int:\n"
                                    '    """Return the product of two integers."""\n'
                                    "    return a * b\n"
                                ),
                            },
                        ),
                        ToolCallRequest(
                            id="p2_2",
                            name="write_file",
                            arguments={
                                "path": "test_calculator.py",
                                "content": (
                                    "from calculator import add, multiply, subtract\n\n\n"
                                    "def test_add() -> None:\n"
                                    "    assert add(2, 3) == 5\n\n\n"
                                    "def test_subtract() -> None:\n"
                                    "    assert subtract(5, 2) == 3\n\n\n"
                                    "def test_multiply() -> None:\n"
                                    "    assert multiply(3, 4) == 12\n"
                                    "    assert multiply(-3, 4) == -12\n"
                                ),
                            },
                        ),
                    ]
                )
            return json_response(
                {
                    "summary": "Added docstring + negative test after conflict resolution.",
                    "files_changed": ["calculator.py", "test_calculator.py"],
                    "conflicts_resolved": True,
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.CODE_REVIEWER:
            return _ok_review()
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        return _ok_uat()

    gw2 = ScriptedGateway(pass2_handler)
    orch2 = FactoryOrchestrator(factory_config, github=github, gateway=gw2)
    res2 = orch2.run_next()

    assert res2 is not None
    assert res2.issue_number == 1  # Preempted P0 issue #2!
    assert res2.is_rework is True
    assert res2.final_status == StatusLabel.READY_FOR_UAT
    assert res2.pr_number == 100  # Updated existing PR in place!
    assert saw_conflict_in_resolver is True
    assert saw_conflict_in_architect is False  # Cleared before Plan!
    assert saw_external_feedback_in_architect is True

    updated_pr = github.find_open_pr_for_issue(1)
    assert updated_pr is not None
    assert "resolved merge conflicts autonomously" in updated_pr.body
    assert github.get_issue(1).has_label(StatusLabel.READY_FOR_UAT.value)


def test_protected_paths_specialists_and_agents_md_ingestion(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    _, seed = disposable_repo
    push_main_commit(
        seed,
        {
            "AGENTS.md": "Always enforce constant-time token comparison in auth modules.",
        },
        message="docs: add AGENTS.md",
    )

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Add auth token helper and login form",
        labels=[StatusLabel.READY.value, "priority:P1"],
        body="## Acceptance Criteria\n- [ ] Secure token validator\n- [ ] Accessible login form\n",
    )

    saw_agents_in_architect = False
    saw_agents_in_developer = False
    security_attempts = 0
    ux_ui_calls = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal saw_agents_in_architect, saw_agents_in_developer, security_attempts, ux_ui_calls
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            if "constant-time token comparison" in messages[-1]["content"]:
                saw_agents_in_architect = True
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Add auth token helper and accessible login form.",
                    "files_to_modify": ["auth/tokens.py", "ui/LoginForm.tsx"],
                    "test_plan": ["pytest -q"],
                    "risk_surfaces": ["security", "ui"],
                }
            )
        if role == RoleName.DEVELOPER:
            if "constant-time token comparison" in messages[1]["content"]:
                saw_agents_in_developer = True
            is_tool_turn = not any(m.get("role") == "tool" for m in messages)
            if is_tool_turn:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"sec_{idx}",
                            name="write_file",
                            arguments={
                                "path": "auth/tokens.py",
                                "content": (
                                    "import hmac\n\n"
                                    "def verify(a: str, b: str) -> bool:\n"
                                    "    return hmac.compare_digest(a, b)\n"
                                ),
                            },
                        ),
                        ToolCallRequest(
                            id=f"ui_{idx}",
                            name="write_file",
                            arguments={
                                "path": "ui/LoginForm.tsx",
                                "content": "export const LoginForm = () => <form aria-label='login' />;\n",
                            },
                        ),
                    ]
                )
            return json_response(
                {
                    "summary": "Implemented auth token validator and accessible login form.",
                    "files_changed": ["auth/tokens.py", "ui/LoginForm.tsx"],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        if role == RoleName.CODE_REVIEWER:
            return _ok_review()
        if role == RoleName.SECURITY_REVIEWER:
            security_attempts += 1
            if security_attempts == 1:
                return json_response(
                    {
                        "decision": "reject",
                        "summary": "Add input length guard in auth/tokens.py.",
                        "findings": [
                            {
                                "severity": "major",
                                "file": "auth/tokens.py",
                                "line": 3,
                                "message": "Empty tokens should be rejected explicitly",
                                "suggestion": "Return False when either token is empty",
                            }
                        ],
                    }
                )
            return json_response(
                {
                    "decision": "approve",
                    "summary": "Constant-time verification and input checks look solid.",
                    "findings": [],
                }
            )
        if role == RoleName.UX_UI_REVIEWER:
            ux_ui_calls += 1
            return json_response(
                {
                    "decision": "approve",
                    "summary": "Accessible form landmark present.",
                    "findings": [],
                }
            )
        return _ok_uat()

    orchestrator = FactoryOrchestrator(
        factory_config, github=github, gateway=ScriptedGateway(handler)
    )
    summary = orchestrator.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_UAT
    assert summary.rework_cycles == 1
    assert saw_agents_in_architect is True
    assert saw_agents_in_developer is True
    assert security_attempts == 2
    assert ux_ui_calls >= 1

    pr = github.find_open_pr_for_issue(1)
    assert pr is not None
    assert "Protected Path Modified" in pr.body
    assert "`auth/tokens.py`" in pr.body
    assert "`code_review`" in pr.body
    assert "`security_review`" in pr.body
    assert "`ux_ui_review`" in pr.body


def test_developer_self_verification_fixes_failure_in_place_without_rework_cycle(
    factory_config: FactoryConfig,
) -> None:
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Add multiply fixed inside developer loop",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    dev_turns = 0
    saw_local_verification_feedback = False

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal dev_turns, saw_local_verification_feedback
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            dev_turns += 1
            if idx == 0:
                # Write buggy code and a test that catches it.
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="dev_bug_1",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n\n\n"
                                    "def multiply(a: int, b: int) -> int:\n"
                                    "    return a + b\n"
                                ),
                            },
                        ),
                        ToolCallRequest(
                            id="dev_bug_2",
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
                    ]
                )
            if idx == 1:
                # Developer prematurely tries to finish without running tests!
                return json_response(
                    {
                        "summary": "Implemented multiply",
                        "files_changed": ["calculator.py", "test_calculator.py"],
                        "local_checks_passed": True,
                    }
                )
            if idx == 2:
                # Must receive [Developer Local Verification Failed] in-context and fix it!
                saw_local_verification_feedback = any(
                    "[Developer Local Verification Failed]" in str(m.get("content", ""))
                    for m in messages
                )
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="dev_fix_1",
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
                        )
                    ]
                )
            return json_response(
                {
                    "summary": "Fixed multiply after local verification caught bug.",
                    "files_changed": ["calculator.py", "test_calculator.py"],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        if role == RoleName.CODE_REVIEWER:
            return _ok_review()
        return _ok_uat()

    captured: list[dict[str, Any]] = []
    gw = ScriptedGateway(handler)
    orchestrator = FactoryOrchestrator(
        factory_config, github=github, gateway=gw, on_event=captured.append
    )
    summary = orchestrator.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_UAT
    # Fixed inside Developer's own loop -> ZERO formal rework cycles!
    assert summary.rework_cycles == 0
    assert saw_local_verification_feedback is True
    assert dev_turns == 4
    # QA only ran once and received already-passing code.
    assert sum(1 for r, _ in gw.calls if r == RoleName.QA_TESTER) == 1
    assert any(e["type"] == "dev_command_completed" for e in captured)
    assert any(e["type"] == "dev_verification_failed" for e in captured)


def test_developer_local_verification_failure_reworks_without_entering_qa(
    factory_config: FactoryConfig,
) -> None:
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Developer fails local check on attempt 0",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    dev_sessions = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal dev_sessions
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            # New Developer session starts when there are only system + user messages.
            if len(messages) == 2:
                dev_sessions += 1
                buggy = dev_sessions == 1
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"w_{dev_sessions}",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n\n\n"
                                    "def multiply(a: int, b: int) -> int:\n"
                                    f"    return {'a + b' if buggy else 'a * b'}\n"
                                ),
                            },
                        ),
                        ToolCallRequest(
                            id=f"t_{dev_sessions}",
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
                    ]
                )
            # In session 1, stubbornly return JSON without editing to trigger Option A rework.
            return json_response(
                {
                    "summary": "Done",
                    "files_changed": ["calculator.py", "test_calculator.py"],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        if role == RoleName.CODE_REVIEWER:
            return _ok_review()
        return _ok_uat()

    captured: list[dict[str, Any]] = []
    gw = ScriptedGateway(handler)
    orchestrator = FactoryOrchestrator(
        factory_config, github=github, gateway=gw, on_event=captured.append
    )
    summary = orchestrator.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_UAT
    assert summary.rework_cycles == 0
    assert dev_sessions == 2

    # Option A: fresh-context retry triggered by developer_verification, NEVER entering QA
    # and NEVER burning formal rework_cycles!
    rework_events = [e for e in captured if e["type"] == "rework_triggered"]
    assert len(rework_events) == 1
    assert rework_events[0]["rejecting_gate"] == "build_verification"
    assert rework_events[0]["is_dev_retry"] is True
    assert rework_events[0]["dev_retry_cycles"] == 1
    assert rework_events[0]["rework_cycles"] == 0
    qa_started_events = [
        e for e in captured if e["type"] == "stage_started" and e.get("stage") == "test"
    ]
    assert len(qa_started_events) == 1


def test_missing_toolchain_escalates_immediately_without_rework_cycles(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    _, seed = disposable_repo
    push_main_commit(
        seed,
        {
            ".factory.yml": (
                "stack: rust\n"
                "commands:\n"
                '  lint: "nonexistent_cargo_bin_xyz fmt --all -- --check"\n'
                '  test: "nonexistent_cargo_bin_xyz test"\n'
            ),
        },
        message="chore: require missing toolchain binary",
    )

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Task on host missing cargo",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        raise AssertionError(
            f"Should escalate before calling {role} when required toolchain is missing"
        )

    gw = ScriptedGateway(handler)
    orchestrator = FactoryOrchestrator(factory_config, github=github, gateway=gw)
    summary = orchestrator.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.NEEDS_HUMAN
    assert summary.rework_cycles == 0
    assert "nonexistent_cargo_bin_xyz" in summary.reason
    assert github.get_issue(1).has_label(StatusLabel.NEEDS_HUMAN.value)
    assert not any(r == RoleName.DEVELOPER for r, _ in gw.calls)
    assert not any(r == RoleName.QA_TESTER for r, _ in gw.calls)


def test_developer_iterates_past_three_local_checks_when_making_progress(
    factory_config: FactoryConfig,
) -> None:
    factory_config.guardrails.max_rework_cycles = 0
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Fix 4 sequential bugs inside developer loop",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    # 5 iterations (4 failing with distinct errors, 5th passing) -> exceeds old 3-try cap!
    impl_versions = [
        "return 1",  # fails test_m1
        "return 12 if a == 3 else 1",  # passes test_m1, fails test_m2
        "return 12 if a == 3 else (0 if a == 0 else 1)",  # passes m1+m2, fails test_m3
        "return 12 if a == 3 else (0 if a == 0 else (-10 if a == -2 else 1))",  # fails test_m4
        "return a * b",  # passes all 4!
    ]
    write_idx = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal write_idx
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            # Alternate: edit file on even turns, attempt to finalize on odd turns.
            if idx % 2 == 0 and write_idx < len(impl_versions):
                body = impl_versions[write_idx]
                write_idx += 1
                calls = [
                    ToolCallRequest(
                        id=f"w_{write_idx}",
                        name="write_file",
                        arguments={
                            "path": "calculator.py",
                            "content": (
                                "def add(a: int, b: int) -> int:\n"
                                "    return a + b\n\n\n"
                                "def multiply(a: int, b: int) -> int:\n"
                                f"    {body}\n"
                            ),
                        },
                    )
                ]
                if write_idx == 1:
                    calls.append(
                        ToolCallRequest(
                            id="w_test",
                            name="write_file",
                            arguments={
                                "path": "test_calculator.py",
                                "content": (
                                    "from calculator import add, multiply\n\n\n"
                                    "def test_add() -> None:\n"
                                    "    assert add(2, 3) == 5\n\n\n"
                                    "def test_m1() -> None:\n"
                                    "    assert multiply(3, 4) == 12\n\n\n"
                                    "def test_m2() -> None:\n"
                                    "    assert multiply(0, 9) == 0\n\n\n"
                                    "def test_m3() -> None:\n"
                                    "    assert multiply(-2, 5) == -10\n\n\n"
                                    "def test_m4() -> None:\n"
                                    "    assert multiply(7, 6) == 42\n"
                                ),
                            },
                        )
                    )
                return LLMResponse(tool_calls=calls)
            return json_response(
                {
                    "summary": f"Iteration {write_idx}",
                    "files_changed": ["calculator.py", "test_calculator.py"],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        if role == RoleName.CODE_REVIEWER:
            return _ok_review()
        return _ok_uat()

    orchestrator = FactoryOrchestrator(
        factory_config, github=github, gateway=ScriptedGateway(handler)
    )
    summary = orchestrator.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_UAT
    assert summary.rework_cycles == 0
    assert write_idx == 5


def test_pipeline_allows_more_than_three_rework_cycles_when_progressing_and_stalls_when_stuck(
    factory_config: FactoryConfig,
) -> None:
    factory_config.guardrails.max_rework_cycles = 0
    factory_config.guardrails.max_stagnant_cycles = 2

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Multi-gate progressing issue",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    qa_calls = 0
    review_calls = 0
    uat_calls = 0
    dev_edits = 0

    def progressing_handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal qa_calls, review_calls, uat_calls, dev_edits
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            if len(messages) == 2:
                dev_edits += 1
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"p_edit_{dev_edits}",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    f"# revision {dev_edits}\n"
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response(
                {"summary": f"Revision {dev_edits}", "files_changed": ["calculator.py"]}
            )
        if role == RoleName.QA_TESTER:
            qa_calls += 1
            if qa_calls <= 2:
                return json_response(
                    {
                        "decision": "fail",
                        "summary": f"QA uncovered edge case #{qa_calls}",
                        "failures": [f"Edge case #{qa_calls} missing"],
                    }
                )
            return _ok_qa()
        if role == RoleName.CODE_REVIEWER:
            review_calls += 1
            if review_calls <= 2:
                return json_response(
                    {
                        "decision": "reject",
                        "summary": f"Code review finding #{review_calls}",
                        "findings": [
                            {
                                "severity": "major",
                                "file": "calculator.py",
                                "line": 1,
                                "message": f"Refactor item #{review_calls}",
                                "suggestion": "Clean up",
                            }
                        ],
                    }
                )
            return _ok_review()
        uat_calls += 1
        if uat_calls == 1:
            return json_response(
                {
                    "decision": "reject",
                    "summary": "Missing final UAT criterion",
                    "criteria_results": [
                        {"criterion": "Final check", "passed": False, "evidence": "Missing"}
                    ],
                    "feedback": "Add final check",
                }
            )
        return _ok_uat()

    orch = FactoryOrchestrator(
        factory_config, github=github, gateway=ScriptedGateway(progressing_handler)
    )
    summary = orch.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_UAT
    # 2 QA + 2 Code Review + 1 UAT = 5 progressing rework cycles -> succeeded cleanly!
    assert summary.rework_cycles == 5

    # Now verify stagnation stops a genuinely stuck run (0 diff change + repeated identical rejection).
    github.create_issue(
        title="Truly stagnant issue",
        labels=[StatusLabel.READY.value, "priority:P0"],
    )

    def stuck_handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            return json_response({"summary": "no changes", "files_changed": []})
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        return json_response(
            {
                "decision": "reject",
                "summary": "Exact same unresolved finding.",
                "findings": [
                    {
                        "severity": "critical",
                        "file": "calculator.py",
                        "line": 1,
                        "message": "Still missing X",
                        "suggestion": "Implement X",
                    }
                ],
            }
        )

    orch_stuck = FactoryOrchestrator(
        factory_config, github=github, gateway=ScriptedGateway(stuck_handler)
    )
    stuck_summary = orch_stuck.run_next()

    assert stuck_summary is not None
    assert stuck_summary.issue_number == 2
    assert stuck_summary.final_status == StatusLabel.NEEDS_HUMAN
    assert "Pipeline stalled" in stuck_summary.reason
    # Cycle 1 reaches code_reviewer (rework_cycles=1); subsequent zero-edit rework attempts
    # are short-circuited at build_verification before wasting QA/Review tokens until stalled!
    assert stuck_summary.rework_cycles == 1


def test_developer_fresh_context_retries_skip_rework_cap_and_receive_worktree_state(
    factory_config: FactoryConfig,
) -> None:
    # Even with a tight explicit max_rework_cycles=1, Developer's own pre-QA fresh-context retries
    # must NOT consume formal QA/Reviewer rework_cycles, and each retry must see existing worktree
    # files + prior Developer summary instead of starting over.
    factory_config.guardrails.max_rework_cycles = 1
    factory_config.guardrails.max_stagnant_cycles = 3

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Fresh-context dev retries preserve worktree context",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    impl_versions = [
        "return 1",  # session 1 -> fails test_m1
        "return 12 if a == 3 else 1",  # session 2 -> fails test_m2 (progress!)
        "return 12 if a == 3 else (0 if a == 0 else 1)",  # session 3 -> fails test_m3 (progress!)
        "return a * b",  # session 4 -> passes all!
    ]
    dev_sessions = 0
    retry_prompts: list[str] = []

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal dev_sessions
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            if len(messages) == 2:
                dev_sessions += 1
                if dev_sessions > 1:
                    retry_prompts.append(str(messages[1]["content"]))
                body = impl_versions[dev_sessions - 1]
                calls = [
                    ToolCallRequest(
                        id=f"fc_w_{dev_sessions}",
                        name="write_file",
                        arguments={
                            "path": "calculator.py",
                            "content": (
                                "def add(a: int, b: int) -> int:\n"
                                "    return a + b\n\n\n"
                                "def multiply(a: int, b: int) -> int:\n"
                                f"    {body}\n"
                            ),
                        },
                    )
                ]
                if dev_sessions == 1:
                    calls.append(
                        ToolCallRequest(
                            id="fc_test",
                            name="write_file",
                            arguments={
                                "path": "test_calculator.py",
                                "content": (
                                    "from calculator import add, multiply\n\n\n"
                                    "def test_add() -> None:\n"
                                    "    assert add(2, 3) == 5\n\n\n"
                                    "def test_m1() -> None:\n"
                                    "    assert multiply(3, 4) == 12\n\n\n"
                                    "def test_m2() -> None:\n"
                                    "    assert multiply(0, 9) == 0\n\n\n"
                                    "def test_m3() -> None:\n"
                                    "    assert multiply(-2, 5) == -10\n"
                                ),
                            },
                        )
                    )
                return LLMResponse(tool_calls=calls)
            # Refuse to edit in-place on sessions 1-3 so each session triggers a fresh-context retry.
            return json_response(
                {
                    "summary": f"Attempt {dev_sessions} summary on calculator.py",
                    "files_changed": ["calculator.py", "test_calculator.py"],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        if role == RoleName.CODE_REVIEWER:
            return _ok_review()
        return _ok_uat()

    captured: list[dict[str, Any]] = []
    orch = FactoryOrchestrator(
        factory_config, github=github, gateway=ScriptedGateway(handler), on_event=captured.append
    )
    summary = orch.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_UAT
    # 3 fresh-context Developer retries occurred, yet formal rework_cycles stayed 0 (did not trip cap=1)!
    assert dev_sessions == 4
    assert summary.rework_cycles == 0

    rework_events = [e for e in captured if e["type"] == "rework_triggered"]
    assert len(rework_events) == 3
    assert all(e["is_dev_retry"] is True for e in rework_events)
    assert [e["dev_retry_cycles"] for e in rework_events] == [1, 2, 3]
    assert all(e["rework_cycles"] == 0 for e in rework_events)

    # Every fresh-context retry must receive the existing worktree state + prior Developer summary.
    assert len(retry_prompts) == 3
    for idx, prompt in enumerate(retry_prompts, start=1):
        assert "## Existing Worktree State (DO NOT Start Over)" in prompt
        assert f"Attempt {idx} summary on calculator.py" in prompt
        assert "`calculator.py`" in prompt
        assert "`test_calculator.py`" in prompt


def test_stagnation_detects_repeated_cargo_hash_noise_without_dev_retry_cap(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    _, seed = disposable_repo
    push_main_commit(
        seed,
        {
            ".factory.yml": (
                "stack: rust\n"
                "commands:\n"
                '  test: "bash scripts/sim_cargo_fail.sh"\n'
            ),
            "scripts/sim_cargo_fail.sh": (
                "#!/usr/bin/env bash\n"
                "count=$(cat .sim_counter 2>/dev/null || echo 0)\n"
                "count=$((count + 1))\n"
                "echo \"$count\" > .sim_counter\n"
                "if [ $((count % 2)) -eq 0 ]; then\n"
                "  echo '   Compiling libc v0.2.155' >&2\n"
                "  echo '   Compiling getrandom v0.2.15' >&2\n"
                "  hash='a88020d1bb3875d1'\n"
                "else\n"
                "  echo '   Compiling getrandom v0.2.15' >&2\n"
                "  echo '   Compiling libc v0.2.155' >&2\n"
                "  hash='deadbeefcafebabe'\n"
                "fi\n"
                "echo \"error[E0425]: cannot find value in $PWD/target/debug/build/getrandom-${hash}/out.rs\" >&2\n"
                "exit 101\n"
            ),
        },
        message="chore: simulate deterministic rust failure with changing cargo hashes",
    )

    factory_config.guardrails.max_stagnant_cycles = 2
    factory_config.guardrails.max_rework_cycles = 0

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Stagnation catches repeated Cargo hash noise even with edits",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    dev_sessions = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal dev_sessions
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            if len(messages) == 2:
                dev_sessions += 1
                # Agent edits a file on every retry (changing git diff), yet the underlying
                # Cargo failure is identical aside from hash suffix + parallel Compiling order.
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"stag_w_{dev_sessions}",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": f"# attempt {dev_sessions}\n",
                            },
                        )
                    ]
                )
            return json_response(
                {
                    "summary": f"Attempt {dev_sessions}",
                    "files_changed": ["calculator.py"],
                    "local_checks_passed": False,
                }
            )
        raise AssertionError(f"Should not reach {role} when Developer is stagnant")

    captured: list[dict[str, Any]] = []
    orch = FactoryOrchestrator(
        factory_config, github=github, gateway=ScriptedGateway(handler), on_event=captured.append
    )
    summary = orch.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.NEEDS_HUMAN
    assert summary.rework_cycles == 0
    assert "Pipeline stalled" in summary.reason
    # Cycle 1 reaches developer_verification (stage rank 0->1); cycles 2 & 3 have the same
    # normalized failure fingerprint -> stagnant_cycles reaches 2 and stops cleanly!
    assert dev_sessions == 3
    rework_events = [e for e in captured if e["type"] == "rework_triggered"]
    assert [e["dev_retry_cycles"] for e in rework_events] == [1, 2, 3]
    assert [e["stagnant_cycles"] for e in rework_events] == [0, 1, 2]


def test_runtime_host_linker_failure_fast_fails_without_developer_retries(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    _, seed = disposable_repo
    push_main_commit(
        seed,
        {
            ".factory.yml": (
                "stack: rust\n"
                "commands:\n"
                '  test: "bash scripts/check_rust.sh"\n'
            ),
            "scripts/check_rust.sh": (
                "#!/usr/bin/env bash\n"
                "echo 'error: linker `cc` not found' >&2\n"
                "exit 101\n"
            ),
        },
        message="chore: simulate host missing C linker behind bash wrapper",
    )

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Rust story on host without C linker behind wrapper script",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    dev_sessions = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal dev_sessions
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            dev_sessions += 1
            return json_response(
                {
                    "summary": "Implemented changes but host linker is missing",
                    "files_changed": [],
                    "local_checks_passed": False,
                }
            )
        raise AssertionError(f"Should escalate before reaching {role}")

    captured: list[dict[str, Any]] = []
    orch = FactoryOrchestrator(
        factory_config, github=github, gateway=ScriptedGateway(handler), on_event=captured.append
    )
    summary = orch.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.NEEDS_HUMAN
    assert summary.rework_cycles == 0
    assert dev_sessions == 1
    assert "Environment toolchain error" in summary.reason
    assert "C linker driver" in summary.reason
    assert github.get_issue(1).has_label(StatusLabel.NEEDS_HUMAN.value)
    assert not any(e["type"] == "rework_triggered" for e in captured)


def test_developer_retry_reasoning_effort_only_escalates_when_configured(
    factory_config: FactoryConfig,
) -> None:
    profile = factory_config.get_active_profile()
    profile.default.reasoning_effort = "low"

    class RecordingGateway(ScriptedGateway):
        def __init__(self, handler: Any) -> None:
            super().__init__(handler)
            self.dev_efforts: list[str | None] = []

        def complete(self, role: RoleName, model_config: Any, messages: Any, tools: Any = None) -> LLMResponse:
            if role == RoleName.DEVELOPER:
                self.dev_efforts.append(model_config.reasoning_effort)
            return super().complete(role, model_config, messages, tools=tools)

    def _run_with_retry_effort(retry_effort: str | None) -> list[str | None]:
        profile.roles[RoleName.DEVELOPER] = {
            **profile.roles.get(RoleName.DEVELOPER, {}),
            "reasoning_effort": "low",
        }
        if retry_effort is None:
            profile.roles[RoleName.DEVELOPER].pop("retry_reasoning_effort", None)
        else:
            profile.roles[RoleName.DEVELOPER]["retry_reasoning_effort"] = retry_effort

        github = InMemoryGitHubControlPlane("sandbox/calculator")
        github.create_issue(
            title=f"Check retry reasoning effort {retry_effort or 'default'}",
            labels=[StatusLabel.READY.value, "priority:P1"],
        )
        review_calls = 0
        dev_edits = 0

        def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
            nonlocal review_calls, dev_edits
            if role == RoleName.PRODUCT_OWNER:
                return _ok_po()
            if role == RoleName.ARCHITECT:
                return _ok_architect()
            if role == RoleName.DEVELOPER:
                if review_calls >= 1 and len(messages) == 2:
                    dev_edits += 1
                    return LLMResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id=f"retry_eff_{dev_edits}",
                                name="write_file",
                                arguments={
                                    "path": "calculator.py",
                                    "content": (
                                        '"""Calculator helpers."""\n'
                                        "def add(a: int, b: int) -> int:\n"
                                        "    return a + b\n"
                                    ),
                                },
                            )
                        ]
                    )
                return json_response(
                    {"summary": "done", "files_changed": ["calculator.py"], "local_checks_passed": True}
                )
            if role == RoleName.QA_TESTER:
                return _ok_qa()
            if role == RoleName.CODE_REVIEWER:
                review_calls += 1
                if review_calls == 1:
                    return json_response(
                        {
                            "decision": "reject",
                            "summary": "Need one rework pass",
                            "findings": [
                                {
                                    "severity": "major",
                                    "file": "calculator.py",
                                    "line": 1,
                                    "message": "Adjust docstring",
                                    "suggestion": "Update docstring",
                                }
                            ],
                        }
                    )
                return _ok_review()
            return _ok_uat()

        gw = RecordingGateway(handler)
        orch = FactoryOrchestrator(factory_config, github=github, gateway=gw)
        summary = orch.run_next()
        assert summary is not None
        assert summary.final_status == StatusLabel.READY_FOR_UAT
        return gw.dev_efforts

    # Default (no retry_reasoning_effort): stays at "low" across initial + rework.
    efforts_default = _run_with_retry_effort(None)
    assert efforts_default[0] == "low"
    assert set(efforts_default[1:]) == {"low"}
    # Explicit retry_reasoning_effort="medium": "low" on initial, "medium" on rework.
    efforts_medium = _run_with_retry_effort("medium")
    assert efforts_medium[0] == "low"
    assert set(efforts_medium[1:]) == {"medium"}


def test_escalation_saves_wip_diff_artifact_and_preserves_local_branch(
    factory_config: FactoryConfig,
) -> None:
    # Small uncached token cap so the run finishes Developer + QA and trips
    # BudgetExceededError during Code Reviewer before any PR is opened.
    factory_config.guardrails.max_tokens_per_issue = 900
    factory_config.guardrails.preserve_wip_on_escalation = True

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Preserve WIP on budget escalation",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            if len(messages) == 2:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="wip_write",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n\n\n"
                                    "def subtract(a: int, b: int) -> int:\n"
                                    "    return a - b\n"
                                ),
                            },
                        )
                    ],
                    usage=TokenUsage(prompt_tokens=100, completion_tokens=50),
                )
            resp = json_response(
                {
                    "summary": "Added subtract()",
                    "files_changed": ["calculator.py"],
                    "local_checks_passed": True,
                }
            )
            resp.usage = TokenUsage(prompt_tokens=100, completion_tokens=50)
            return resp
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        # Push uncached token total over 900 inside Code Reviewer so escalation triggers cleanly.
        resp = json_response(
            {
                "decision": "reject",
                "summary": "Needs unit test for subtract()",
                "findings": [],
            }
        )
        resp.usage = TokenUsage(prompt_tokens=500, completion_tokens=100)
        return resp

    orch = FactoryOrchestrator(
        factory_config, github=github, gateway=ScriptedGateway(handler)
    )
    summary = orch.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.NEEDS_HUMAN
    assert "Token cap exceeded" in summary.reason

    # 1. Diff artifact was saved in audit history even though no PR was opened.
    assert orch.audit.has_diff_artifact(summary.run_id)
    saved_diff = orch.audit.get_diff_artifact(summary.run_id) or ""
    assert "def subtract" in saved_diff

    # 2. Local WIP branch survived worktree cleanup with the checkpointed commit.
    assert orch.workspace._branch_exists(f"refs/heads/{summary.branch_name}")
    # 3. Issue status comment reports the preserved local WIP branch.
    status_comments = [c.body for c in github.get_issue(1).comments]
    assert any("WIP changes checkpointed on local branch" in body for body in status_comments)


def test_code_review_minor_only_rejection_auto_approves_without_rework_loop(
    factory_config: FactoryConfig,
) -> None:
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Add multiply helper",
        labels=[StatusLabel.READY.value, "priority:P1"],
        body="Add multiply(a, b) to calculator.py.",
    )
    dev_passes = 0
    review_passes = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal dev_passes, review_passes
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            if len(messages) == 2:
                dev_passes += 1
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"minor_dev_{dev_passes}",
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
                        )
                    ]
                )
            return json_response(
                {
                    "summary": "Added multiply()",
                    "files_changed": ["calculator.py"],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        if role == RoleName.CODE_REVIEWER:
            review_passes += 1
            return json_response(
                {
                    "decision": "reject",
                    "summary": "Minor naming nit only",
                    "findings": [
                        {
                            "severity": "minor",
                            "file": "calculator.py",
                            "line": 5,
                            "message": "Consider adding a docstring to multiply()",
                            "suggestion": "Add one-line docstring",
                        }
                    ],
                }
            )
        return _ok_uat()

    orch = FactoryOrchestrator(factory_config, github=github, gateway=ScriptedGateway(handler))
    summary = orch.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert summary.rework_cycles == 0
    assert dev_passes == 1
    assert review_passes == 1
    code_review_events = [
        ev
        for ev in orch.audit.get_role_events(summary.run_id)
        if ev["role"] == RoleName.CODE_REVIEW.value
    ]
    assert len(code_review_events) == 1
    assert code_review_events[0]["decision"] == "approve"
    artifact = orch.audit.get_role_event_artifact(summary.run_id, int(code_review_events[0]["id"]))
    assert artifact is not None
    assert len(artifact["structured_output"]["findings"]) == 1
    assert artifact["structured_output"]["findings"][0]["severity"] == "minor"


def test_code_review_major_finding_still_triggers_rework_loop(
    factory_config: FactoryConfig,
) -> None:
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Add multiply helper with major fix",
        labels=[StatusLabel.READY.value, "priority:P1"],
        body="Add multiply(a, b) to calculator.py.",
    )
    dev_passes = 0
    review_passes = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal dev_passes, review_passes
        if role == RoleName.PRODUCT_OWNER:
            return _ok_po()
        if role == RoleName.ARCHITECT:
            return _ok_architect()
        if role == RoleName.DEVELOPER:
            if len(messages) == 2:
                dev_passes += 1
                body = (
                    "def add(a: int, b: int) -> int:\n"
                    "    return a + b\n\n\n"
                    "def multiply(a: int, b: int) -> int:\n"
                    f"    return a * b  # pass {dev_passes}\n"
                )
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"major_dev_{dev_passes}",
                            name="write_file",
                            arguments={"path": "calculator.py", "content": body},
                        )
                    ]
                )
            return json_response(
                {
                    "summary": f"Pass {dev_passes}",
                    "files_changed": ["calculator.py"],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.QA_TESTER:
            return _ok_qa()
        if role == RoleName.CODE_REVIEWER:
            review_passes += 1
            if review_passes == 1:
                return json_response(
                    {
                        "decision": "reject",
                        "summary": "Found major defect",
                        "findings": [
                            {
                                "severity": "major",
                                "file": "calculator.py",
                                "line": 5,
                                "message": "Missing edge case handling",
                                "suggestion": "Handle edge case",
                            }
                        ],
                    }
                )
            return _ok_review()
        return _ok_uat()

    orch = FactoryOrchestrator(factory_config, github=github, gateway=ScriptedGateway(handler))
    summary = orch.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert summary.rework_cycles == 1
    assert dev_passes == 2
    assert review_passes == 2





