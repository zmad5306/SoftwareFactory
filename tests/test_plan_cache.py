"""Tests for persistent content-addressed Plan caching across retries and reworks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response, push_main_commit

from vibefab.audit import classify_role_event
from vibefab.config import ExternalUATConfig, FactoryConfig, RouterConfig, TargetRepoConfig
from vibefab.frontier import FrontierTurnRequest, FrontierTurnResult, MockFrontierProvider
from vibefab.github_client import STATUS_COMMENT_MARKER, InMemoryGitHubControlPlane
from vibefab.llm import LLMResponse, ToolCallRequest
from vibefab.models import (
    ArchitectOutput,
    GitHubIssue,
    IssueComment,
    MergeConflictFile,
    MergeConflictInfo,
    RoleName,
    StatusLabel,
    TokenUsage,
)
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.plan_cache import (
    compute_plan_input_fingerprint,
    load_cached_plan,
    plan_cache_path,
    save_cached_plan,
)


def test_plan_fingerprint_ignores_bot_status_comments_and_invalidates_on_real_changes(
    tmp_path: Path,
) -> None:
    target_cfg = TargetRepoConfig(stack="rust")
    base_issue = GitHubIssue(
        number=36,
        title="[Story] Crypto blob sealing",
        body="Seal blobs with AEAD.",
        labels=[StatusLabel.CHANGES_REQUESTED.value, "area:crypto"],
        comments=[
            IssueComment(id=1, author="reviewer", body="Please fix filename validation."),
            IssueComment(
                id=2,
                author="vibefab[bot]",
                body=f"{STATUS_COMMENT_MARKER}\n### Status: needs-human\nEscalated.",
            ),
        ],
    )

    fp1 = compute_plan_input_fingerprint(
        target_repo="owner/veil",
        issue=base_issue,
        existing_pr=None,
        conflict_info=None,
        is_rework=True,
        base_branch_sha="abc123",
        target_config=target_cfg,
    )

    # Updating VibeFab's own status comment must NOT bust the cached Plan.
    issue_updated_status = base_issue.model_copy(
        update={
            "comments": [
                IssueComment(id=1, author="reviewer", body="Please fix filename validation."),
                IssueComment(
                    id=2,
                    author="vibefab[bot]",
                    body=f"{STATUS_COMMENT_MARKER}\n### Status: in-progress\nRetrying run 3.",
                ),
            ]
        }
    )
    fp2 = compute_plan_input_fingerprint(
        target_repo="owner/veil",
        issue=issue_updated_status,
        existing_pr=None,
        conflict_info=None,
        is_rework=True,
        base_branch_sha="abc123",
        target_config=target_cfg,
    )
    assert fp1 == fp2

    # A new human/reviewer comment MUST invalidate the cached Plan.
    issue_new_comment = base_issue.model_copy(
        update={
            "comments": [
                *base_issue.comments,
                IssueComment(id=3, author="zach", body="Also tighten the header length check."),
            ]
        }
    )
    fp_comment = compute_plan_input_fingerprint(
        target_repo="owner/veil",
        issue=issue_new_comment,
        existing_pr=None,
        conflict_info=None,
        is_rework=True,
        base_branch_sha="abc123",
        target_config=target_cfg,
    )
    assert fp_comment != fp1

    # Moving base_branch_sha (new commit on main) MUST invalidate the cached Plan.
    fp_main = compute_plan_input_fingerprint(
        target_repo="owner/veil",
        issue=base_issue,
        existing_pr=None,
        conflict_info=None,
        is_rework=True,
        base_branch_sha="def456",
        target_config=target_cfg,
    )
    assert fp_main != fp1

    # New merge conflict MUST invalidate the cached Plan.
    fp_conflict = compute_plan_input_fingerprint(
        target_repo="owner/veil",
        issue=base_issue,
        existing_pr=None,
        conflict_info=MergeConflictInfo(
            has_conflicts=True,
            conflicting_files=[MergeConflictFile(path="crates/veil-crypto/src/lib.rs")],
        ),
        is_rework=True,
        base_branch_sha="abc123",
        target_config=target_cfg,
    )
    assert fp_conflict != fp1

    # Save & load round-trip.
    arch = ArchitectOutput(
        decision="proceed",
        plan_summary="Fix validation and header checks",
        files_to_modify=["crates/veil-crypto/src/blob_stream.rs"],
    )
    saved_path = save_cached_plan(
        tmp_path,
        target_repo="owner/veil",
        issue_number=36,
        fingerprint=fp1,
        source_run_id="issue-36-run1",
        source_model="antigravity/gemini-helium (medium)",
        source_route="frontier_plan",
        architect_output=arch,
    )
    assert saved_path == plan_cache_path(tmp_path, "owner/veil", 36)
    loaded = load_cached_plan(
        tmp_path, target_repo="owner/veil", issue_number=36, expected_fingerprint=fp1
    )
    assert loaded is not None
    assert loaded.source_run_id == "issue-36-run1"
    assert loaded.architect_output.files_to_modify == ["crates/veil-crypto/src/blob_stream.rs"]
    assert (
        load_cached_plan(
            tmp_path, target_repo="owner/veil", issue_number=36, expected_fingerprint=fp_comment
        )
        is None
    )


def test_deterministic_cached_plan_classifies_as_deterministic_zero_frontier() -> None:
    tier, eff_role = classify_role_event("plan", "deterministic-cached-plan")
    assert tier == "deterministic"
    assert eff_role == "plan"


def test_retry_reuses_persisted_frontier_plan_with_zero_frontier_calls_and_invalidates_on_change(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    _, seed = disposable_repo
    factory_config.router = RouterConfig(
        enabled=True,
        frontier_plan_enabled=True,
        cache_plans=True,
        multi_step_build_enabled=False,
        local_auto_merge_enabled=False,
    )
    factory_config.external_uat = ExternalUATConfig(enabled=False)

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        title="Harden crypto signing helper",
        labels=[StatusLabel.CHANGES_REQUESTED.value, "priority:P0", "area:crypto"],
        body="Fix edge case in `calculator.py`.",
    )
    github.add_issue_comment(1, "Please add multiply(a, b) to calculator.py and test it.")

    frontier_plan_calls = 0

    def plan_fn(request: FrontierTurnRequest) -> FrontierTurnResult:
        nonlocal frontier_plan_calls
        frontier_plan_calls += 1
        plan_payload = {
            "decision": "proceed",
            "plan_summary": f"Frontier plan #{frontier_plan_calls}: add multiply to calculator.py",
            "files_to_modify": ["calculator.py", "test_calculator.py"],
            "test_plan": ["pytest -q"],
            "build_brief": ["Add multiply(a, b) -> a * b in calculator.py"],
            "targeted_test_command": "pytest -q",
            "build_steps": [],
            "risk_surfaces": ["crypto"],
            "conflict_resolution_strategy": "",
            "blocked_reason": "",
            "missing_prerequisites": [],
        }
        return FrontierTurnResult(
            provider="mock",
            model="gemini-helium",
            effort="medium",
            raw_text=json.dumps(plan_payload),
            usage=TokenUsage(prompt_tokens=60_000, completion_tokens=1_300),
            elapsed_seconds=1.0,
        )

    plan_provider = MockFrontierProvider(handler=plan_fn)

    # --- Run 1: Frontier Plan executes once and persists cache, then Build fails -> needs-human ---
    def failing_build_handler(
        role: RoleName, messages: list[dict[str, Any]], idx: int
    ) -> LLMResponse:
        if role == RoleName.DEVELOPER:
            # Simulates a failed zero-edit Build pass.
            return json_response({"summary": "Failed to edit", "files_changed": []})
        return json_response({"decision": "approve", "summary": "ok", "findings": []})

    factory_config.guardrails.max_stagnant_cycles = 1
    orch1 = FactoryOrchestrator(
        factory_config,
        github=github,
        gateway=ScriptedGateway(failing_build_handler),
        plan_provider=plan_provider,
    )
    res1 = orch1.run_next()
    assert res1 is not None
    assert res1.final_status == StatusLabel.NEEDS_HUMAN
    assert frontier_plan_calls == 1
    assert plan_cache_path(factory_config.plan_cache_dir, "sandbox/calculator", 1).is_file()

    # --- Run 2: Retry with identical feedback & base SHA -> MUST reuse cached Plan (0 Frontier calls!) ---
    github.set_status_label(1, StatusLabel.CHANGES_REQUESTED)
    factory_config.guardrails.max_stagnant_cycles = 3
    events_run2: list[dict[str, Any]] = []

    def succeeding_handler(
        role: RoleName, messages: list[dict[str, Any]], idx: int
    ) -> LLMResponse:
        if role == RoleName.DEVELOPER:
            if len(messages) == 2:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="w1",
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
                            id="w2",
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
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.QA_TESTER:
            return json_response({"decision": "pass", "summary": "ok", "failures": []})
        if role in {RoleName.CODE_REVIEWER, RoleName.SECURITY_REVIEWER}:
            return json_response({"decision": "approve", "summary": "ok", "findings": []})
        return json_response(
            {"decision": "accept", "summary": "ok", "criteria_results": [], "feedback": ""}
        )

    orch2 = FactoryOrchestrator(
        factory_config,
        github=github,
        gateway=ScriptedGateway(succeeding_handler),
        plan_provider=plan_provider,
        on_event=events_run2.append,
    )
    res2 = orch2.run_next()
    assert res2 is not None
    assert res2.final_status == StatusLabel.READY_FOR_MERGE
    # Zero additional Frontier Plan calls!
    assert frontier_plan_calls == 1
    assert any(e.get("type") == "plan_cache_hit" for e in events_run2)
    prov2 = orch2.audit.get_run_provenance(res2.run_id)
    assert prov2 is not None
    assert prov2["frontier_calls"] == 0
    assert prov2["frontier_uncached_tokens"] == 0

    # --- Run 3: New comment or main commit invalidates the cache and triggers fresh Plan ---
    push_main_commit(seed, {"README.md": "# updated main\n"}, message="chore: advance main")
    github.set_status_label(1, StatusLabel.CHANGES_REQUESTED)
    orch3 = FactoryOrchestrator(
        factory_config,
        github=github,
        gateway=ScriptedGateway(succeeding_handler),
        plan_provider=plan_provider,
    )
    res3 = orch3.run_issue(1, force_rework=True)
    assert res3 is not None
    assert frontier_plan_calls == 2
