"""Unit and integration tests for Product Owner Scope Check and extensible automated Rescoper."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import ScriptedGateway, json_response

from vibefab.config import FactoryConfig
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.issue_parser import parse_issue_metadata
from vibefab.llm import LLMResponse
from vibefab.models import RoleName, StatusLabel, TokenUsage
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.rescope import (
    AntigravityRescopeProvider,
    CustomCommandRescopeProvider,
    MockRescopeProvider,
    RescopedChildIssue,
    RescopePlan,
    RescopeProviderError,
    RescopeRequest,
    RescopeRunResult,
    ResolvedRescopeSettings,
    create_default_rescope_registry,
    discover_issue_planner_skill,
    extract_rescope_plan_from_text,
    rewrite_issue_depends_on,
)
from vibefab.rescope.executor import (
    _toposort_children,
    extract_tracked_sub_issues,
    maybe_complete_tracking_parent,
)
from vibefab.scheduler import build_queue_snapshot, validate_direct_run_eligibility


def test_extract_rescope_plan_from_fenced_and_envelope_json() -> None:
    plan_dict = {
        "decision": "split",
        "rationale": "Bundled 3 distinct concerns.",
        "children": [
            {"key": "a", "title": "[Story] Part A", "summary": "Core"},
            {"key": "b", "title": "[Story] Part B", "summary": "Harness", "depends_on_keys": ["a"]},
        ],
        "terminal_keys": ["b"],
        "confidence": "high",
    }
    fenced = f"Here is the decomposition:\n```json\n{json.dumps(plan_dict)}\n```\n"
    parsed = extract_rescope_plan_from_text(fenced)
    assert parsed.decision == "split"
    assert [c.key for c in parsed.children] == ["a", "b"]

    envelope = json.dumps({"structured_output": plan_dict, "usage": {"prompt_tokens": 10}})
    parsed_env = extract_rescope_plan_from_text(envelope)
    assert parsed_env.terminal_keys == ["b"]


def test_toposort_children_orders_dag_and_rejects_cycles() -> None:
    children = [
        RescopedChildIssue(key="c", title="C", depends_on_keys=["b"]),
        RescopedChildIssue(key="a", title="A"),
        RescopedChildIssue(key="b", title="B", depends_on_keys=["a"]),
    ]
    ordered = _toposort_children(children)
    assert [c.key for c in ordered] == ["a", "b", "c"]

    cyclic = [
        RescopedChildIssue(key="a", title="A", depends_on_keys=["b"]),
        RescopedChildIssue(key="b", title="B", depends_on_keys=["a"]),
    ]
    with pytest.raises(RescopeProviderError, match="Circular dependency"):
        _toposort_children(cyclic)


def test_rewrite_issue_depends_on_updates_meta_and_plain_lines_without_touching_prefix_matches() -> (
    None
):
    body = (
        "<!-- factory-meta\n"
        "depends_on: [#10, #100]\n"
        "-->\n\n"
        "Depends on: #10, #101\n\n"
        "Body mentions #10 in prose and #100 elsewhere.\n"
    )
    updated = rewrite_issue_depends_on(body, 10, [41, 42])
    assert "depends_on: [#41, #42, #100]" in updated
    assert "Depends on: #41, #42, #101" in updated
    # Prose outside depends_on lines and #100/#101 are untouched.
    assert "Body mentions #10 in prose and #100 elsewhere." in updated


def test_antigravity_and_custom_command_rescope_providers(tmp_path: Path) -> None:
    reg = create_default_rescope_registry()
    assert reg.list_providers() == ["antigravity", "claude", "codex", "command", "mock"]
    agy = reg.create("agy", {"binary": "agy", "mode": "auto"})
    assert isinstance(agy, AntigravityRescopeProvider)
    assert agy.normalize_model("neon") == "gemini-4-neon"
    assert agy.normalize_effort("extra-high") == "xhigh"

    # Discover bundled vibefab-issue-planner skill template even from an empty repo.
    skill = discover_issue_planner_skill(tmp_path)
    assert skill is not None
    assert skill.name == "vibefab-issue-planner"

    # Execute CustomCommandRescopeProvider against a real Python subprocess.
    script = tmp_path / "fake_rescoper.py"
    script.write_text(
        "import json, sys\n"
        "print(json.dumps({\n"
        '  "decision": "split",\n'
        '  "rationale": "Custom CLI split",\n'
        '  "children": [\n'
        '    {"key": "s1", "title": "[Story] Slice 1", "summary": "First"},\n'
        '    {"key": "s2", "title": "[Story] Slice 2", "summary": "Second", "depends_on_keys": ["s1"]}\n'
        "  ],\n"
        '  "terminal_keys": ["s2"]\n'
        "}))\n",
        encoding="utf-8",
    )
    custom = CustomCommandRescopeProvider(
        options={"command": [sys.executable, str(script), "{issue_number}", "{schema_file}"]}
    )
    assert custom.is_available()[0] is True

    github = InMemoryGitHubControlPlane("sandbox/demo")
    iss = github.create_issue(title="Big issue", body="Too broad")
    req = RescopeRequest(
        repo_name="sandbox/demo",
        worktree_path=tmp_path,
        issue=iss,
        metadata=parse_issue_metadata(iss),
        scope_issues=["Too broad"],
        suggested_splits=[],
        prompt="split this",
        settings=ResolvedRescopeSettings(provider="command", model="default", effort="high"),
    )
    res = custom.run_rescope(req)
    assert res.plan.decision == "split"
    assert len(res.plan.children) == 2


def test_po_scope_check_labels_needs_rescope_when_auto_rescoper_disabled(
    factory_config: FactoryConfig,
) -> None:
    factory_config.rescope.enabled = False
    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="[Story] Crypto Core, Storage Drivers & Valgrind Suite",
        body="Bundled mega-story",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.PRODUCT_OWNER:
            return json_response(
                {
                    "decision": "needs_rescope",
                    "summary": "Oversized bundled issue",
                    "scope_issues": ["Bundles 3 unrelated subsystems into one PR"],
                    "suggested_splits": ["Core crypto", "Storage driver", "Valgrind suite"],
                }
            )
        raise AssertionError(f"Should not enter {role} after Scope Check rejection")

    orch = FactoryOrchestrator(factory_config, github=github, gateway=ScriptedGateway(handler))
    summary = orch.run_next()

    assert summary is not None
    assert summary.final_status == StatusLabel.NEEDS_RESCOPE
    assert "Bundles 3 unrelated subsystems" in summary.reason
    issue = github.get_issue(1)
    assert issue.state == "open"
    assert issue.has_label(StatusLabel.NEEDS_RESCOPE.value)
    assert any("vibefab rescope --issue 1" in c.body for c in issue.comments)


def test_po_scope_check_auto_rescopes_creates_children_and_rewires_dependents(
    factory_config: FactoryConfig,
) -> None:
    factory_config.rescope.enabled = True
    factory_config.rescope.auto_apply = True
    factory_config.rescope.run_inline = True

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=9,
        title="[Story] Workspace Scaffold",
        state="closed",
        labels=["story", StatusLabel.DONE.value],
    )
    github.create_issue(
        number=10,
        title="[Story] SecretBuffer, PurgeRegistry & Valgrind Suite",
        body="<!-- factory-meta\ndepends_on: [#9]\n-->\n\nMega-story.",
        labels=["story", "phase-1", "area:crypto", StatusLabel.READY.value, "priority:P1"],
    )
    github.create_issue(
        number=11,
        title="[Story] AEAD Encryption",
        body="<!-- factory-meta\ndepends_on: [#10]\n-->\n\nDepends on: #10",
        labels=["story", "phase-1", "area:crypto", StatusLabel.READY.value, "priority:P1"],
    )

    def po_handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        if role == RoleName.PRODUCT_OWNER:
            return json_response(
                {
                    "decision": "needs_rescope",
                    "summary": "Combines FFI SecretBuffer, PurgeRegistry, and Valgrind harness",
                    "scope_issues": ["Mixes unsafe FFI, lifecycle registry, and Valgrind harness"],
                    "suggested_splits": ["SecretBuffer", "PurgeRegistry", "Valgrind suite"],
                }
            )
        raise AssertionError(f"Should not enter {role}")

    def mock_rescoper_fn(req: RescopeRequest) -> RescopeRunResult:
        assert req.issue.number == 10
        assert "Mixes unsafe FFI" in req.prompt
        plan = RescopePlan(
            decision="split",
            rationale="Split into 3 cohesive slices.",
            children=[
                RescopedChildIssue(
                    key="10a",
                    title="[Story] Swap-Pinned SecretBuffer",
                    summary="Core SecretBuffer with mlock + zeroize.",
                    acceptance_criteria=["SecretBuffer locks and zeroes pages."],
                    out_of_scope=["PurgeRegistry and Valgrind"],
                ),
                RescopedChildIssue(
                    key="10b",
                    title="[Story] SharedSecretHandle & PurgeRegistry",
                    summary="Shared handle and single-call teardown registry.",
                    acceptance_criteria=["PurgeRegistry::on_file_close() scrubs all handles."],
                    depends_on_keys=["10a"],
                ),
                RescopedChildIssue(
                    key="10c",
                    title="[Story] Valgrind & /proc/self/mem Scrubbing Suite",
                    summary="Automated memory-scrubbing verification script.",
                    acceptance_criteria=["bash scripts/verify-memory-scrubbing.sh exits 0."],
                    depends_on_keys=["10b"],
                ),
            ],
            terminal_keys=["10c"],
        )
        return RescopeRunResult(
            provider="mock",
            model="mock-planner",
            effort="high",
            plan=plan,
            usage=TokenUsage(prompt_tokens=400, completion_tokens=200),
        )

    orch = FactoryOrchestrator(
        factory_config,
        github=github,
        gateway=ScriptedGateway(po_handler),
        rescope_provider=MockRescopeProvider(handler=mock_rescoper_fn),
    )
    summary = orch.run_next()

    assert summary is not None
    assert summary.issue_number == 10
    assert summary.final_status == StatusLabel.TRACKING
    assert "3 linked sub-issue(s)" in summary.reason

    # Parent #10 stays OPEN with its PO-authored title and body 100% untouched,
    # labeled status:tracking, with native sub-issues linked and a summary comment.
    parent = github.get_issue(10)
    assert parent.state == "open"
    assert parent.title == "[Story] SecretBuffer, PurgeRegistry & Valgrind Suite"
    assert parent.body == "<!-- factory-meta\ndepends_on: [#9]\n-->\n\nMega-story."
    assert parent.has_label(StatusLabel.TRACKING.value)
    assert not parent.has_label(StatusLabel.READY.value)
    assert "area:crypto" in parent.labels
    assert any("Created Sub-Issues" in c.body for c in parent.comments)
    assert extract_tracked_sub_issues(parent, github.list_issues(state="all")) == [12, 13, 14]
    # Native GitHub sub-issue links recorded for #12, #13, #14.
    assert github._sub_issues[10] == [100_012, 100_013, 100_014]

    # Direct dispatch rejects status:tracking parents unless --allow-unready is used.
    with pytest.raises(ValueError, match="status:tracking"):
        validate_direct_run_eligibility(parent)

    # Board rolls up the open tracking parent #10 dynamically from its sub-issues
    # (#12 is ready_eligible -> parent rolls up to ready_eligible, NOT Done or Untracked),
    # keeping its external PO `depends_on` clean ([9]) and exposing dangling `sub_issues`.
    from vibefab.ui.board import build_board_payload

    board = build_board_payload(
        github.list_issues(state="all"),
        open_prs=[],
        audit=orch.audit,
        target_repo=factory_config.target_repo,
    )
    done_nums = [i["number"] for i in board["issues"] if i["bucket"] == "done"]
    assert 9 in done_nums
    assert 10 not in done_nums
    parent_card = next(i for i in board["issues"] if i["number"] == 10)
    assert parent_card["bucket"] == "ready_eligible"
    assert parent_card["status_label"] == StatusLabel.TRACKING.value
    assert parent_card["depends_on"] == [9]
    assert parent_card["sub_issue_progress"]["total"] == 3
    assert parent_card["sub_issue_progress"]["done"] == 0
    assert [s["number"] for s in parent_card["sub_issues"]] == [12, 13, 14]
    assert "0/3 sub-issues done" in parent_card["reason"]
    child_card = next(i for i in board["issues"] if i["number"] == 12)
    assert child_card["split_from"] == 10

    # When child #12 enters in-progress, parent #10 rolls up directly into `in_progress`!
    github.set_status_label(12, StatusLabel.IN_PROGRESS)
    board_running = build_board_payload(
        github.list_issues(state="all"),
        open_prs=[],
        audit=orch.audit,
        target_repo=factory_config.target_repo,
    )
    parent_running = next(i for i in board_running["issues"] if i["number"] == 10)
    assert parent_running["bucket"] == "in_progress"
    assert "Running #12" in parent_running["reason"]
    github.set_status_label(12, StatusLabel.READY)

    # Children #12, #13, #14 created with proper DAG chaining and inherited labels.
    c1, c2, c3 = github.get_issue(12), github.get_issue(13), github.get_issue(14)
    assert c1.title == "[Story] Swap-Pinned SecretBuffer"
    assert c1.has_label(StatusLabel.READY.value)
    assert c1.has_label("area:crypto")
    assert c1.has_label("priority:P1")
    assert parse_issue_metadata(c1).depends_on == [9]
    assert parse_issue_metadata(c2).depends_on == [12]
    assert parse_issue_metadata(c3).depends_on == [13]

    # Downstream PO issue #11 body is UNTOUCHED and naturally waits on open parent #10.
    downstream = github.get_issue(11)
    assert downstream.body == "<!-- factory-meta\ndepends_on: [#10]\n-->\n\nDepends on: #10"
    assert parse_issue_metadata(downstream).depends_on == [10]

    # Scheduler sees #12 as eligible, #10 as tracking (never dispatched), and #13, #14, #11 waiting.
    snap = build_queue_snapshot(github.list_issues(state="all"))
    assert [w.issue.number for w in snap.ready_eligible] == [12]
    assert snap.tracking == [10]
    assert dict(snap.waiting_on_dependencies) == {11: [10], 13: [12], 14: [13]}

    # Completing #12 and #13 keeps tracking parent #10 open and downstream #11 waiting.
    github.set_status_label(12, StatusLabel.DONE)
    github.close_issue(12)
    assert maybe_complete_tracking_parent(github, github.get_issue(12)) == []
    assert github.get_issue(10).state == "open"
    assert github.get_issue(10).has_label(StatusLabel.TRACKING.value)

    github.set_status_label(13, StatusLabel.DONE)
    github.close_issue(13)
    assert maybe_complete_tracking_parent(github, github.get_issue(13)) == []
    assert github.get_issue(10).state == "open"

    # Completing final sub-issue #14 auto-closes tracking parent #10 (without altering its body)
    # and immediately unblocks downstream #11 in the scheduler!
    github.set_status_label(14, StatusLabel.DONE)
    github.close_issue(14)
    closed_parents = maybe_complete_tracking_parent(github, github.get_issue(14))
    assert closed_parents == [10]

    completed_parent = github.get_issue(10)
    assert completed_parent.state == "closed"
    assert completed_parent.has_label(StatusLabel.DONE.value)
    assert completed_parent.body == "<!-- factory-meta\ndepends_on: [#9]\n-->\n\nMega-story."
    assert any("VibeFab Sub-Issues Complete" in c.body for c in completed_parent.comments)

    snap_after = build_queue_snapshot(github.list_issues(state="all"))
    assert [w.issue.number for w in snap_after.ready_eligible] == [11]
    assert snap_after.tracking == []


def test_rescope_dry_run_proposes_split_without_mutating_issues(
    factory_config: FactoryConfig,
) -> None:
    factory_config.rescope.enabled = True
    factory_config.rescope.auto_apply = False

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=10,
        title="[Story] Huge Story",
        labels=[StatusLabel.NEEDS_RESCOPE.value, "priority:P1"],
    )
    github.create_issue(
        number=11,
        title="[Story] Downstream",
        body="<!-- factory-meta\ndepends_on: [#10]\n-->\n",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    orch = FactoryOrchestrator(
        factory_config,
        github=github,
        gateway=ScriptedGateway(lambda r, m, i: json_response({})),
        rescope_provider=MockRescopeProvider(),
    )
    summary = orch.run_next()

    assert summary is not None
    assert summary.run_id.startswith("rescope-10-")
    assert summary.final_status == StatusLabel.NEEDS_RESCOPE
    assert len(github.list_issues(state="all")) == 2  # No child issues created in dry-run
    assert github.get_issue(10).state == "open"
    assert parse_issue_metadata(github.get_issue(11)).depends_on == [10]
    assert any("Proposed Child Issues" in c.body for c in github.get_issue(10).comments)


def test_frontier_parent_acceptance_gate_approves_followups_and_fails_closed(
    factory_config: FactoryConfig,
    tmp_path: Path,
) -> None:
    from vibefab.audit import AuditStore
    from vibefab.frontier import (
        FrontierProviderError,
        FrontierTurnRequest,
        FrontierTurnResult,
        MockFrontierProvider,
    )

    factory_config.rescope.verify_parent_on_complete = True
    factory_config.rescope.parent_verify_tier = "standard"
    factory_config.rescope.parent_verify_max_rounds = 2
    factory_config.rescope.parent_verify_max_followup_issues = 2

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    audit = AuditStore(tmp_path / "audit.sqlite", tmp_path / "runs")
    audit.start_run("run-parent-accept", "sandbox/calculator", 13, "Sub 2", "vibefab/sub-2", False)

    # 1) PO parent #10 (P0 -> escalates parent verification to `deep`), 2 completed sub-issues, 1 downstream #11.
    github.create_issue(
        number=10,
        title="[User Story] End-to-End Encrypted Sync",
        body="### Acceptance Criteria\n- [ ] Encrypt blobs\n- [ ] Verify pin store end-to-end",
        labels=["story", "priority:P0", StatusLabel.TRACKING.value],
    )
    github.add_issue_comment(10, "<!-- vibefab-sub-issues: [12, 13] -->\nCreated sub-issues")
    github.create_issue(
        number=11,
        title="[User Story] Downstream Feature",
        body="<!-- vibefab-meta\ndepends_on: [#10]\n-->\n",
        labels=["story", "priority:P1", StatusLabel.READY.value],
    )
    github.create_issue(
        number=12,
        title="[Story] Crypto Core",
        body="<!-- vibefab-meta\nsplit_from: #10\n-->\n",
        state="closed",
        labels=["story", "priority:P0", StatusLabel.DONE.value],
    )
    github.create_issue(
        number=13,
        title="[Story] Pin Store",
        body="<!-- vibefab-meta\nsplit_from: #10\n-->\n",
        state="closed",
        labels=["story", "priority:P0", StatusLabel.DONE.value],
    )

    seen_requests: list[FrontierTurnRequest] = []

    def _verifier(req: FrontierTurnRequest) -> FrontierTurnResult:
        seen_requests.append(req)
        assert req.read_only is True
        assert req.stage == "parent_accept"
        if len(seen_requests) == 1:
            return FrontierTurnResult(
                provider="mock",
                model="gemini-4-neon",
                effort="high",
                payload={
                    "decision": "needs_followup",
                    "summary": "Pin store is not wired into blob decryption path.",
                    "verified_criteria": ["Encrypt blobs"],
                    "gaps": [
                        {
                            "title": "Wire pin store into blob open path",
                            "severity": "critical",
                            "summary": "Call verify_pin() before AEAD open in veil-cli.",
                            "acceptance_criteria": ["Tampered blob fails pre-decrypt check."],
                            "files": ["crates/veil-cli/src/open.rs"],
                        }
                    ],
                    "confidence": "high",
                },
                usage=TokenUsage(prompt_tokens=1200, completion_tokens=300),
            )
        return FrontierTurnResult(
            provider="mock",
            model="gemini-4-neon",
            effort="high",
            payload={
                "decision": "approve",
                "summary": "All PO acceptance criteria and cross-crate wiring verified.",
                "verified_criteria": ["Encrypt blobs", "Verify pin store end-to-end"],
                "gaps": [],
                "confidence": "high",
            },
            usage=TokenUsage(prompt_tokens=1000, completion_tokens=200),
        )

    provider = MockFrontierProvider(handler=_verifier)

    # Round 1: needs_followup -> parent stays open as status:tracking and remediation #14 is filed!
    closed_r1 = maybe_complete_tracking_parent(
        github,
        github.get_issue(13),
        config=factory_config,
        worktree_path=tmp_path,
        audit=audit,
        run_id="run-parent-accept",
        iteration=1,
        frontier_provider_override=provider,
    )
    assert closed_r1 == []
    parent_r1 = github.get_issue(10)
    assert parent_r1.state == "open"
    assert parent_r1.has_label(StatusLabel.TRACKING.value)
    assert parent_r1.body == "### Acceptance Criteria\n- [ ] Encrypt blobs\n- [ ] Verify pin store end-to-end"
    # P0 parent escalated to `deep` tier (gemini-4-neon / high)
    assert seen_requests[0].effort == "high"
    # Remediation sub-issue #14 created, ready, and linked natively under #10
    followup = github.get_issue(14)
    assert followup.has_label(StatusLabel.READY.value)
    assert followup.has_label("priority:P0")
    assert "split_from: #10" in followup.body
    assert 100_014 in github._sub_issues[10]
    # Downstream #11 still blocked while #10 is open
    assert [w.issue.number for w in build_queue_snapshot(github.list_issues(state="all")).ready_eligible] == [14]

    # Round 2: complete remediation #14 -> Frontier approves -> #10 closes & #11 unblocks!
    github.set_status_label(14, StatusLabel.DONE)
    github.close_issue(14)
    closed_r2 = maybe_complete_tracking_parent(
        github,
        github.get_issue(14),
        config=factory_config,
        worktree_path=tmp_path,
        audit=audit,
        run_id="run-parent-accept",
        iteration=2,
        frontier_provider_override=provider,
    )
    assert closed_r2 == [10]
    parent_done = github.get_issue(10)
    assert parent_done.state == "closed"
    assert parent_done.has_label(StatusLabel.DONE.value)
    assert any("Parent Story Verified & Complete" in c.body for c in parent_done.comments)
    assert [w.issue.number for w in build_queue_snapshot(github.list_issues(state="all")).ready_eligible] == [11]

    # 2) Fail-closed on Frontier provider error -> keeps parent open and escalates to status:needs-human!
    github.create_issue(
        number=20,
        title="[User Story] Provider Error Test",
        body="AC",
        labels=["story", "priority:P1", StatusLabel.TRACKING.value],
    )
    github.add_issue_comment(20, "<!-- vibefab-sub-issues: [21] -->")
    github.create_issue(
        number=21,
        title="[Story] Only Sub",
        body="<!-- vibefab-meta\nsplit_from: #20\n-->\n",
        state="closed",
        labels=["story", "priority:P1", StatusLabel.DONE.value],
    )

    def _failing_verifier(_req: FrontierTurnRequest) -> FrontierTurnResult:
        raise FrontierProviderError("CLI offline")

    closed_err = maybe_complete_tracking_parent(
        github,
        github.get_issue(21),
        config=factory_config,
        worktree_path=tmp_path,
        frontier_provider_override=MockFrontierProvider(handler=_failing_verifier),
    )
    assert closed_err == []
    parent_err = github.get_issue(20)
    assert parent_err.state == "open"
    assert parent_err.has_label(StatusLabel.NEEDS_HUMAN.value)
    assert any("ESCALATED (Verification Error)" in c.body for c in parent_err.comments)


def test_plan_needs_rescope_routes_to_rescope_instead_of_blocked(
    factory_config: FactoryConfig,
) -> None:
    """When Plan identifies an oversized multi-crate greenfield User Story, returning
    decision='needs_rescope' routes directly into Rescope (forwarding Plan's scope_issues &
    suggested_splits) instead of dead-ending the issue in status:blocked."""
    from vibefab.models import RoleName
    from vibefab.roles.runner import architect_output_json_schema

    schema = architect_output_json_schema()
    assert "needs_rescope" in schema["properties"]["decision"]["enum"]
    assert "scope_issues" in schema["properties"]
    assert "suggested_splits" in schema["properties"]

    factory_config.rescope.enabled = False  # mark status:needs-rescope cleanly with splits comment
    factory_config.router.frontier_plan_enabled = False
    github = InMemoryGitHubControlPlane("sandbox/veil")
    github.create_issue(
        number=30,
        title="[User Story] Isolated Document Processing",
        body="Bootstrap veil-sandbox, veil-lok-worker, and veil-desktop.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    def _handler(role: RoleName, _messages: list[dict[str, Any]], _idx: int) -> Any:
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Isolated doc processing",
                    "acceptance_criteria": ["Sandbox + worker + desktop"],
                    "out_of_scope": [],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "needs_rescope",
                    "plan_summary": "Spans 3 unbuilt crates; decompose into ordered child stories.",
                    "files_to_modify": [],
                    "test_plan": [],
                    "blocked_reason": "Requires bootstrapping veil-sandbox, veil-lok-worker, and veil-desktop.",
                    "scope_issues": ["Spans 3 new workspace crates and protected CI config"],
                    "suggested_splits": [
                        "[Story] veil-sandbox core + OS isolation",
                        "[Story] veil-lok-worker ephemeral worker",
                        "[Story] veil-desktop Office tab lifecycle",
                    ],
                }
            )
        raise AssertionError(f"Should not advance past Plan into {role}")

    orch = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=ScriptedGateway(_handler),
    )
    summary = orch.run_issue(30)
    assert summary.final_status == StatusLabel.NEEDS_RESCOPE
    issue30 = github.get_issue(30)
    assert issue30.has_label(StatusLabel.NEEDS_RESCOPE.value)
    assert not issue30.has_label(StatusLabel.BLOCKED.value)
    assert any("veil-sandbox core + OS isolation" in c.body for c in issue30.comments)


def test_execute_rescope_concurrent_lock_and_idempotency_prevents_duplicate_children(
    factory_config: FactoryConfig,
    tmp_path: Path,
) -> None:
    """Two overlapping execute_rescope calls for the same issue must serialize on the
    per-issue lock and skip the second split once the issue is labeled status:tracking."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from vibefab.audit import AuditStore
    from vibefab.issue_parser import parse_issue_metadata
    from vibefab.rescope.base import RescopeProvider
    from vibefab.rescope.executor import execute_rescope

    github = InMemoryGitHubControlPlane("sandbox/veil")
    issue30 = github.create_issue(
        number=30,
        title="[User Story] Isolated Document Processing",
        body="Large multi-platform sandbox story.",
        labels=[StatusLabel.NEEDS_RESCOPE.value, "priority:P1"],
    )
    audit = AuditStore(tmp_path / "audit.db", tmp_path / "artifacts")

    entered = threading.Event()
    release = threading.Event()
    provider_calls = {"count": 0}

    class _SlowRescopeProvider(RescopeProvider):
        name = "slow-mock"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_rescope(self, request: Any, on_event: Any = None) -> RescopeRunResult:
            del on_event
            provider_calls["count"] += 1
            entered.set()
            release.wait(timeout=3.0)
            return RescopeRunResult(
                provider="slow-mock",
                model="test-model",
                effort="medium",
                plan=RescopePlan(
                    decision="split",
                    rationale="Split into core and platform backend.",
                    children=[
                        RescopedChildIssue(key="core", title="[Story] Core Sandbox"),
                        RescopedChildIssue(
                            key="linux",
                            title="[Story] Linux Sandbox",
                            depends_on_keys=["core"],
                        ),
                    ],
                ),
            )

    provider = _SlowRescopeProvider()
    metadata = parse_issue_metadata(issue30)

    def _call(run_suffix: str) -> Any:
        return execute_rescope(
            config=factory_config,
            target_config=None,
            github=github,
            worktree_path=tmp_path,
            audit=audit,
            issue=issue30,
            metadata=metadata,
            run_id=f"rescope-30-{run_suffix}",
            iteration=1,
            provider_override=provider,
            cli_auto_apply=True,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut1 = pool.submit(_call, "a")
        assert entered.wait(timeout=2.0)
        fut2 = pool.submit(_call, "b")
        # Give thread 2 a moment to block on the per-issue lock before releasing thread 1
        release.set()
        outcomes = [fut1.result(timeout=5.0), fut2.result(timeout=5.0)]

    decisions = sorted(o.decision for o in outcomes)
    assert decisions == ["skipped", "split_applied"]
    assert provider_calls["count"] == 1

    # Exactly 2 child issues created (plus original parent #30 = 3 total issues)
    all_issues = github.list_issues(state="all")
    child_issues = [i for i in all_issues if i.number != 30]
    assert len(child_issues) == 2
    assert github.get_issue(30).has_label(StatusLabel.TRACKING.value)


def test_board_rollup_expands_nested_tracking_subissues_and_excludes_cancelled_duplicates(
    tmp_path: Path,
) -> None:
    """Nested tracking sub-issues (depth 2: #8 -> #75 -> #94/#95) must expand into leaf
    work items on the root parent card so active grandchildren show as Running, while
    closed not-planned duplicates (#79/#80/#81) are excluded from done counts and pills."""
    from vibefab.audit import AuditStore
    from vibefab.ui.board import build_board_payload

    github = InMemoryGitHubControlPlane("sandbox/veil")
    audit = AuditStore(tmp_path / "audit.db", tmp_path / "artifacts")

    github.create_issue(
        number=8,
        title="[User Story] Guided 3-Step Sign-In",
        body="Parent user story.",
        labels=[StatusLabel.TRACKING.value, "priority:P1"],
    )
    github.create_issue(
        number=75,
        title="[Story] Server Identity, Session & TOTP Stores",
        body="<!-- vibefab-meta\nsplit_from: #8\nsplit_depth: 1\n-->\nSplit again.",
        labels=[StatusLabel.TRACKING.value, "priority:P1"],
    )
    github.create_issue(
        number=76,
        title="[Story] Argon2id Auth API",
        body="<!-- vibefab-meta\ndepends_on: [#75]\nsplit_from: #8\nsplit_depth: 1\n-->\nAuth API.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )
    github.create_issue(
        number=79,
        title="[Story] Duplicate Auth Middleware",
        body="<!-- vibefab-meta\nsplit_from: #8\nsplit_depth: 1\n-->\nDuplicate.",
        labels=["priority:P1"],
    )
    github.close_issue(79, state_reason="not_planned")

    github.create_issue(
        number=80,
        title="[Story] Duplicate Keystore (no state_reason)",
        body="<!-- vibefab-meta\nsplit_from: #8\nsplit_depth: 1\n-->\nDuplicate.",
        labels=["priority:P1"],
    )
    github.close_issue(80)

    github.create_issue(
        number=94,
        title="[Story] Identity & Session Stores",
        body="<!-- vibefab-meta\nsplit_from: #75\nsplit_depth: 2\n-->\nActive leaf.",
        labels=[StatusLabel.IN_PROGRESS.value, "priority:P1"],
    )
    github.create_issue(
        number=95,
        title="[Story] TOTP Store",
        body="<!-- vibefab-meta\ndepends_on: [#94]\nsplit_from: #75\nsplit_depth: 2\n-->\nWaiting leaf.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    board = build_board_payload(
        github.list_issues(state="all"),
        open_prs=[],
        audit=audit,
        target_repo="sandbox/veil",
    )

    card8 = next(i for i in board["issues"] if i["number"] == 8)
    assert card8["bucket"] == "in_progress"
    assert [s["number"] for s in card8["sub_issues"]] == [94, 95, 76]
    sub94 = next(s for s in card8["sub_issues"] if s["number"] == 94)
    assert sub94["bucket"] == "in_progress"
    assert card8["sub_issue_progress"]["total"] == 3
    assert card8["sub_issue_progress"]["done"] == 0
    assert card8["sub_issue_progress"]["in_progress"] == 1
    assert card8["reason"] == "0/3 sub-issues done · Running #94"

    # Intermediate tracking parent #75 also rolls up its leaves cleanly
    card75 = next(i for i in board["issues"] if i["number"] == 75)
    assert card75["bucket"] == "in_progress"
    assert [s["number"] for s in card75["sub_issues"]] == [94, 95]
    assert card75["reason"] == "0/2 sub-issues done · Running #94"

    # Cancelled duplicates #79 and #80 are excluded from board Done column too
    board_nums = {i["number"] for i in board["issues"]}
    assert 79 not in board_nums
    assert 80 not in board_nums
