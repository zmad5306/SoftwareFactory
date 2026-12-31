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

    # Board places the open tracking parent #10 in waiting_on_dependencies (never Done or Untracked),
    # showing live sub-issue progress while keeping real completed #9 in Done.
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
    assert parent_card["bucket"] == "waiting_on_dependencies"
    assert parent_card["status_label"] == StatusLabel.TRACKING.value
    assert "Tracking sub-issues (0/3 done)" in parent_card["reason"]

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
