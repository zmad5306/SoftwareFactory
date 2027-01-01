"""Comprehensive unit & integration tests for the Autonomous Local-First Complexity & Risk Router."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response
from fastapi.testclient import TestClient

from vibefab.audit import AuditStore, classify_role_event
from vibefab.config import (
    AdversarialSecurityConfig,
    ExternalUATConfig,
    FactoryConfig,
    FrontierTiersConfig,
    FrontierTierSpec,
    RescopeConfig,
    RouterConfig,
    TargetRepoConfig,
    resolve_frontier_tier,
)
from vibefab.frontier import FrontierTurnRequest, FrontierTurnResult, MockFrontierProvider
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.issue_parser import parse_issue_metadata
from vibefab.models import (
    ArchitectOutput,
    CommandEvidence,
    GitHubIssue,
    IntegrityCheckReport,
    IntegrityViolation,
    RoleName,
    RunRouterDecisions,
    RunSummary,
    StatusLabel,
    TokenUsage,
)
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.rescope.custom_command import MockRescopeProvider
from vibefab.rescope.models import (
    RescopedChildIssue,
    RescopePlan,
    RescopeRequest,
    RescopeRunResult,
)
from vibefab.router import (
    compute_split_depth,
    count_diff_loc,
    evaluate_pre_build_route,
    evaluate_pre_merge_route,
    extract_subsystems,
    parse_estimated_loc_hint,
)
from vibefab.uat.custom_command import MockExternalUATProvider
from vibefab.uat.models import UAT_APPROVAL_MARKER
from vibefab.ui.runtime import FactoryRuntimeManager
from vibefab.ui.server import create_app


def _make_diff(additions: int = 10, deletions: int = 5, filename: str = "src/app.py") -> str:
    lines = [
        f"diff --git a/{filename} b/{filename}",
        f"--- a/{filename}",
        f"+++ b/{filename}",
        f"@@ -1,{deletions} +1,{additions} @@",
    ]
    lines.extend(f"-old_line_{i}" for i in range(deletions))
    lines.extend(f"+new_line_{i}" for i in range(additions))
    return "\n".join(lines) + "\n"


def _make_happy_gateway(
    *,
    files_to_modify: list[str] | None = None,
    risk_surfaces: list[str] | None = None,
    write_path: str = "calculator.py",
    write_content: str | None = None,
) -> ScriptedGateway:
    planned = files_to_modify or ["calculator.py", "test_calculator.py"]
    surfaces = risk_surfaces or []

    def handler(role: RoleName, messages: list[dict[str, Any]], call_idx: int) -> Any:
        del messages
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Atomic feature story.",
                    "acceptance_criteria": ["Implementation works and tests pass"],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Modify target files cleanly.",
                    "files_to_modify": planned,
                    "test_plan": ["pytest -q"],
                    "build_brief": ["Implement requested change and add test"],
                    "risk_surfaces": surfaces,
                }
            )
        if role == RoleName.BUILD:
            if call_idx == 0:
                from vibefab.llm import LLMResponse, ToolCallRequest

                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCallRequest(
                            id="tc-1",
                            name="write_file",
                            arguments={
                                "path": write_path,
                                "content": write_content
                                or (
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n\n"
                                    "def subtract(a: int, b: int) -> int:\n"
                                    "    return a - b\n"
                                ),
                            },
                        )
                    ],
                    usage=TokenUsage(prompt_tokens=100, completion_tokens=50),
                )
            return json_response(
                {
                    "summary": f"Updated {write_path}",
                    "files_changed": [write_path],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "All checks passed."})
        if role in {RoleName.CODE_REVIEW, RoleName.SECURITY_REVIEW, RoleName.UX_UI_REVIEW}:
            return json_response({"decision": "approve", "summary": "LGTM", "findings": []})
        if role == RoleName.ACCEPT:
            return json_response(
                {
                    "decision": "accept",
                    "summary": "All criteria met.",
                    "criteria_results": [
                        {
                            "criterion": "Implementation works and tests pass",
                            "passed": True,
                            "evidence": "pytest passed",
                        }
                    ],
                }
            )
        raise AssertionError(f"Unexpected role: {role}")

    return ScriptedGateway(handler)


# ---------------------------------------------------------------------------
# 1. 3-Tier Frontier Profiles & Router Config
# ---------------------------------------------------------------------------


def test_frontier_tiers_defaults_and_overrides() -> None:
    assert resolve_frontier_tier("fast", "antigravity") == ("gemini-helium", "low")
    assert resolve_frontier_tier("standard", "antigravity") == ("gemini-helium", "medium")
    assert resolve_frontier_tier("deep", "antigravity") == ("gemini-4-neon", "high")

    assert resolve_frontier_tier("fast", "claude") == ("haiku", "low")
    assert resolve_frontier_tier("standard", "claude") == ("sonnet", "medium")
    assert resolve_frontier_tier("deep", "claude") == ("opus", "high")

    assert resolve_frontier_tier("fast", "codex") == ("default", "low")
    assert resolve_frontier_tier("standard", "codex") == ("default", "medium")
    assert resolve_frontier_tier("deep", "codex") == ("default", "high")

    # Provider alias support
    assert resolve_frontier_tier("fast", "agy") == ("gemini-helium", "low")
    assert resolve_frontier_tier("standard", "claude-code") == ("sonnet", "medium")

    # Custom FrontierTiersConfig override
    custom = FrontierTiersConfig(
        fast=FrontierTierSpec(model="custom-fast", effort="low"),
        providers={"claude": {"deep": FrontierTierSpec(model="claude-opus-custom", effort="xhigh")}},
    )
    assert custom.resolve_frontier_tier("fast", "antigravity") == ("custom-fast", "low")
    assert custom.resolve_frontier_tier("deep", "claude") == ("claude-opus-custom", "xhigh")

    # Per-issue vibefab-meta & label overrides win over tier defaults
    issue = GitHubIssue(
        number=7,
        title="Custom model override",
        body="<!-- vibefab-meta\nmerge_model: meta-model\nmerge_effort: medium\n-->\n",
        labels=["merge-model:label-model", "merge-effort:high"],
    )
    meta = parse_issue_metadata(issue)
    assert resolve_frontier_tier("fast", "antigravity", issue_metadata=meta) == (
        "label-model",
        "high",
    )


def test_top_level_frontier_tiers_and_example_yaml() -> None:
    cfg = FactoryConfig.model_validate(
        {
            "target_repo": "owner/repo",
            "frontier_tiers": {
                "fast": {"model": "my-fast", "effort": "low"},
                "standard": {"model": "my-std", "effort": "medium"},
            },
        }
    )
    assert cfg.router.enabled is True
    assert cfg.router.resolve_frontier_tier("fast", "antigravity") == ("my-fast", "low")
    assert cfg.frontier_tiers.resolve_frontier_tier("standard", "antigravity") == (
        "my-std",
        "medium",
    )

    example = FactoryConfig.from_yaml(Path("vibefab.example.yml"))
    assert example.router.enabled is True
    assert example.router.multi_step_build_enabled is True
    assert example.router.max_build_steps == 6
    assert example.router.max_single_pr_loc == 2500
    assert example.router.max_single_pr_subsystems == 3
    assert example.router.frontier_plan_min_estimated_loc == 500
    assert example.router.local_max_files == 6
    assert example.router.local_auto_merge_enabled is True
    assert example.router.consolidate_adversarial_and_merge is True
    assert example.router.skip_frontier_test_rerun_when_verified is True


# ---------------------------------------------------------------------------
# 2. Helper Utilities
# ---------------------------------------------------------------------------


def test_router_helpers_subsystems_loc_and_split_depth() -> None:
    assert extract_subsystems(["src/vibefab/router.py", "tests/test_router.py"]) == ["src/vibefab"]
    assert extract_subsystems(
        [
            "crates/veil-crypto/src/aead.rs",
            "crates/veil-storage/src/s3.rs",
            "crates/veil-server/src/api.rs",
        ]
    ) == ["crates/veil-crypto", "crates/veil-server", "crates/veil-storage"]

    assert parse_estimated_loc_hint("Estimated Scope: ~350-750 LOC across 4 files") == 750
    assert parse_estimated_loc_hint("", {"estimated_loc": 680}) == 680
    assert parse_estimated_loc_hint("No LOC mention here.") == 0

    add, dele = count_diff_loc(_make_diff(additions=12, deletions=4))
    assert (add, dele) == (12, 4)

    # Split depth lineage via split_from chain
    root = GitHubIssue(number=1, title="Root epic story", body="Original issue")
    child1 = GitHubIssue(
        number=2,
        title="Child 1",
        body="<!-- vibefab-meta\nsplit_from: #1\n-->\n",
    )
    child2 = GitHubIssue(
        number=3,
        title="Grandchild 2",
        body="<!-- vibefab-meta\nsplit_from: #2\n-->\n",
    )
    assert compute_split_depth(root, parse_issue_metadata(root), all_issues=[root, child1, child2]) == 0
    assert compute_split_depth(child1, parse_issue_metadata(child1), all_issues=[root, child1, child2]) == 1
    assert compute_split_depth(child2, parse_issue_metadata(child2), all_issues=[root, child1, child2]) == 2


# ---------------------------------------------------------------------------
# 3. Pre-Build Route Evaluator
# ---------------------------------------------------------------------------


def test_pre_build_local_vs_auto_split_vs_escape_and_max_depth() -> None:
    cfg = FactoryConfig(target_repo="owner/repo")
    target = TargetRepoConfig()

    # Routine small story -> local_build
    small_issue = GitHubIssue(number=10, title="Add helper", body="Simple change (~120 LOC).")
    small_plan = ArchitectOutput(
        plan_summary="Add helper",
        files_to_modify=["src/vibefab/helper.py", "tests/test_helper.py"],
    )
    d_local = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=small_issue,
        metadata=parse_issue_metadata(small_issue),
        architect_output=small_plan,
    )
    assert d_local.route == "local_build"
    assert d_local.frontier_tier == "none"
    assert d_local.risk_level == "low"

    # Oversized by file count -> auto_split at fast tier
    many_files_plan = ArchitectOutput(
        plan_summary="Big refactor",
        files_to_modify=[f"src/vibefab/mod_{i}.py" for i in range(8)],
    )
    d_split_fast = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=small_issue,
        metadata=parse_issue_metadata(small_issue),
        architect_output=many_files_plan,
        split_depth=0,
    )
    assert d_split_fast.route == "auto_split"
    assert d_split_fast.frontier_tier == "fast"
    assert d_split_fast.resolved_model == "gemini-helium"
    assert d_split_fast.resolved_effort == "low"

    # Oversized across 3+ subsystems -> auto_split at standard tier
    multi_subsys_plan = ArchitectOutput(
        plan_summary="Cross-crate change",
        files_to_modify=[
            "crates/veil-core/src/id.rs",
            "crates/veil-storage/src/s3.rs",
            "crates/veil-server/src/routes.rs",
        ],
    )
    d_split_std = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=small_issue,
        metadata=parse_issue_metadata(small_issue),
        architect_output=multi_subsys_plan,
        split_depth=1,
    )
    assert d_split_std.route == "auto_split"
    assert d_split_std.frontier_tier == "standard"
    assert d_split_std.resolved_model == "gemini-helium"
    assert d_split_std.resolved_effort == "medium"

    # At max_split_depth: does NOT infinitely split; tries local first, then escapes after 1 local failure
    d_depth_first = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=small_issue,
        metadata=parse_issue_metadata(small_issue),
        architect_output=many_files_plan,
        split_depth=2,
        prior_failed_local_runs=0,
    )
    assert d_depth_first.route == "local_build"
    assert any("split depth" in r.lower() for r in d_depth_first.reasons)

    d_depth_escape = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=small_issue,
        metadata=parse_issue_metadata(small_issue),
        architect_output=many_files_plan,
        split_depth=2,
        prior_failed_local_runs=1,
        frontier_builds_today=1,
    )
    assert d_depth_escape.route == "frontier_build_escape"
    assert d_depth_escape.frontier_tier == "standard"

    # Indivisible crypto story that failed locally once -> deep Frontier escape
    crypto_plan = ArchitectOutput(
        plan_summary="Fix AEAD nonce derivation",
        files_to_modify=["crates/veil-crypto/src/aead.rs"],
        risk_surfaces=["crypto"],
    )
    d_crypto_escape = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=small_issue,
        metadata=parse_issue_metadata(small_issue),
        architect_output=crypto_plan,
        prior_failed_local_runs=1,
        frontier_builds_today=0,
    )
    assert d_crypto_escape.route == "frontier_build_escape"
    assert d_crypto_escape.frontier_tier == "deep"
    assert d_crypto_escape.resolved_model == "gemini-4-neon"
    assert d_crypto_escape.resolved_effort == "high"

    # Daily Frontier build cap exhausted -> needs_human
    d_cap_hit = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=small_issue,
        metadata=parse_issue_metadata(small_issue),
        architect_output=crypto_plan,
        prior_failed_local_runs=1,
        frontier_builds_today=3,
    )
    assert d_cap_hit.route == "needs_human"

    # Explicit tier:frontier label -> direct escape
    frontier_labeled = GitHubIssue(
        number=11,
        title="Complex story",
        labels=["status:ready", "tier:frontier"],
    )
    d_labeled = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=frontier_labeled,
        metadata=parse_issue_metadata(frontier_labeled),
        architect_output=small_plan,
    )
    assert d_labeled.route == "frontier_build_escape"
    assert d_labeled.frontier_tier == "standard"

    # At max_split_depth with a multi-step plan whose step slightly exceeds per-step heuristics,
    # still choose multi_step_local_build (even if daily Frontier cap is reached) instead of
    # discarding the steps and stranding the issue in needs_human.
    from vibefab.models import BuildStep

    leaf_multi_step_plan = ArchitectOutput(
        plan_summary="3-step server store + conformance",
        files_to_modify=[f"crates/veil-server/src/f{i}.rs" for i in range(12)],
        risk_surfaces=["crypto"],
        build_steps=[
            BuildStep(
                step_id="step-1",
                title="Bootstrap schema & types",
                goal="Create SQL migrations and shared store types",
                files_to_modify=[f"crates/veil-server/src/f{i}.rs" for i in range(8)],
                estimated_loc=420,
            ),
            BuildStep(
                step_id="step-2",
                title="Dual backends",
                goal="Implement InMemory and Postgres backends",
                files_to_modify=[f"crates/veil-server/src/f{i}.rs" for i in range(8, 11)],
                estimated_loc=520,
            ),
            BuildStep(
                step_id="step-3",
                title="Conformance suite",
                goal="Verify parity across both backends",
                files_to_modify=["crates/veil-server/src/f11.rs"],
                estimated_loc=380,
            ),
        ],
    )
    d_leaf_multi = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=small_issue,
        metadata=parse_issue_metadata(small_issue),
        architect_output=leaf_multi_step_plan,
        split_depth=3,
        prior_failed_local_runs=1,
        frontier_builds_today=4,
    )
    assert d_leaf_multi.route == "multi_step_local_build"
    assert any("split depth" in r.lower() for r in d_leaf_multi.reasons)

    # On a PR rework (round 1/3, is_rework=True), historical pre-PR local failures and an
    # exhausted daily Frontier cap MUST NOT abort the rework to needs_human — route to local_build!
    d_rework_round1 = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=small_issue,
        metadata=parse_issue_metadata(small_issue),
        architect_output=many_files_plan,
        is_rework=True,
        split_depth=3,
        prior_failed_local_runs=3,
        prior_merge_rejections=1,
        frontier_builds_today=5,
    )
    assert d_rework_round1.route == "local_build"

    # Large PR rework (round 1/3) with multi-step plan -> multi_step_local_build!
    d_rework_multi = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=small_issue,
        metadata=parse_issue_metadata(small_issue),
        architect_output=leaf_multi_step_plan,
        is_rework=True,
        split_depth=3,
        prior_failed_local_runs=3,
        prior_merge_rejections=1,
        frontier_builds_today=5,
    )
    assert d_rework_multi.route == "multi_step_local_build"
    assert any("rework" in r.lower() for r in d_rework_multi.reasons)

    # Repeated Merge rejections (2+) STILL escalate to Frontier even if Plan emitted build_steps
    d_rework_escape = evaluate_pre_build_route(
        config=cfg,
        target_config=target,
        issue=small_issue,
        metadata=parse_issue_metadata(small_issue),
        architect_output=leaf_multi_step_plan,
        is_rework=True,
        split_depth=3,
        prior_failed_local_runs=1,
        prior_merge_rejections=2,
        frontier_builds_today=0,
    )
    assert d_rework_escape.route == "frontier_build_escape"


# ---------------------------------------------------------------------------
# 4. Pre-Merge Route Evaluator
# ---------------------------------------------------------------------------


def test_pre_merge_low_medium_high_escalation_overrides_and_disabled() -> None:
    cfg = FactoryConfig(target_repo="owner/repo")
    target = TargetRepoConfig()
    issue = GitHubIssue(number=20, title="Routine update", body="Clean small PR.")
    meta = parse_issue_metadata(issue)

    # Low Risk -> Local Auto-Merge (0 Frontier calls)
    d_low = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        changed_files=["src/utils.py", "tests/test_utils.py"],
        diff_text=_make_diff(additions=40, deletions=10, filename="src/utils.py"),
        rework_cycles=0,
        merge_round=1,
    )
    assert d_low.route == "local_auto_merge"
    assert d_low.risk_level == "low"
    assert d_low.frontier_tier == "none"
    assert d_low.resolved_model == ""
    assert d_low.consolidated_adversarial_security is False

    # Clean human-sized low-risk PR (850 LOC <= 1000, 10 files <= 12) -> Local Auto-Merge
    d_low_human = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        changed_files=[f"src/mod_{i}.py" for i in range(10)],
        diff_text=_make_diff(additions=700, deletions=150, filename="src/mod_0.py"),
        rework_cycles=0,
        merge_round=1,
    )
    assert d_low_human.route == "local_auto_merge"
    assert d_low_human.risk_level == "low"
    assert d_low_human.frontier_tier == "none"

    # Medium Risk (size > 1000 LOC) -> Frontier Merge at fast tier
    d_med_size = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        changed_files=["src/feature.py"],
        diff_text=_make_diff(additions=920, deletions=180, filename="src/feature.py"),
        merge_round=1,
    )
    assert d_med_size.route == "frontier_merge"
    assert d_med_size.risk_level == "medium"
    assert d_med_size.frontier_tier == "fast"
    assert d_med_size.resolved_model == "gemini-helium"
    assert d_med_size.resolved_effort == "low"
    assert d_med_size.consolidated_adversarial_security is False

    # Medium Risk (files > 12) -> Frontier Merge at fast tier
    d_med_files = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        changed_files=[f"src/file_{i}.py" for i in range(13)],
        diff_text=_make_diff(additions=50, deletions=10, filename="src/file_0.py"),
        merge_round=1,
    )
    assert d_med_files.route == "frontier_merge"
    assert d_med_files.risk_level == "medium"
    assert d_med_files.frontier_tier == "fast"

    # Round 2 escalation: fast -> standard
    d_med_round2 = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        changed_files=["src/feature.py"],
        diff_text=_make_diff(additions=920, deletions=180, filename="src/feature.py"),
        merge_round=2,
    )
    assert d_med_round2.frontier_tier == "standard"
    assert d_med_round2.resolved_effort == "medium"

    # Medium Risk (SQL migration / protected path) -> standard, escalating to deep on round 2
    d_mig_r1 = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        changed_files=["migrations/0012_add_users.sql"],
        diff_text=_make_diff(additions=20, deletions=0, filename="migrations/0012_add_users.sql"),
        merge_round=1,
    )
    assert d_mig_r1.route == "frontier_merge"
    assert d_mig_r1.risk_level == "medium"
    assert d_mig_r1.frontier_tier == "standard"

    d_mig_r2 = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        changed_files=["migrations/0012_add_users.sql"],
        diff_text=_make_diff(additions=20, deletions=0, filename="migrations/0012_add_users.sql"),
        merge_round=2,
    )
    assert d_mig_r2.frontier_tier == "deep"

    # High Risk (adversarial_security_paths: crypto) -> deep + consolidated adversarial security
    d_high_crypto = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        changed_files=["crates/veil-crypto/src/aead.rs"],
        diff_text=_make_diff(additions=25, deletions=5, filename="crates/veil-crypto/src/aead.rs"),
    )
    assert d_high_crypto.route == "frontier_merge"
    assert d_high_crypto.risk_level == "high"
    assert d_high_crypto.frontier_tier == "deep"
    assert d_high_crypto.resolved_model == "gemini-4-neon"
    assert d_high_crypto.resolved_effort == "high"
    assert d_high_crypto.consolidated_adversarial_security is True

    # High Risk (blocking integrity violation) -> deep + consolidated
    bad_integrity = IntegrityCheckReport(
        passed=False,
        summary="1 production stub violation",
        violations=[
            IntegrityViolation(
                kind="production_stub",
                file="src/store.rs",
                message="todo!() found",
            )
        ],
    )
    d_high_integrity = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        changed_files=["src/store.rs"],
        diff_text=_make_diff(additions=10, deletions=0, filename="src/store.rs"),
        integrity_report=bad_integrity,
    )
    assert d_high_integrity.risk_level == "high"
    assert d_high_integrity.frontier_tier == "deep"
    assert d_high_integrity.consolidated_adversarial_security is True

    # High Risk (verification hygiene warnings) -> deep
    hygiene_ev = [
        CommandEvidence(
            name="test",
            command="pytest -q",
            exit_code=0,
            hygiene_warnings=["Silent skip pattern detected: valgrind not found"],
        )
    ]
    d_high_hygiene = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        changed_files=["src/utils.py"],
        diff_text=_make_diff(additions=10, deletions=0, filename="src/utils.py"),
        qa_command_evidence=hygiene_ev,
    )
    assert d_high_hygiene.risk_level == "high"
    assert d_high_hygiene.frontier_tier == "deep"

    # Explicit per-issue merge-effort:high + merge-model override
    override_issue = GitHubIssue(
        number=21,
        title="Force deep merge",
        body="Small change.",
        labels=["merge-model:custom-neon", "merge-effort:high"],
    )
    d_override = evaluate_pre_merge_route(
        config=cfg,
        target_config=target,
        issue=override_issue,
        metadata=parse_issue_metadata(override_issue),
        changed_files=["src/utils.py"],
        diff_text=_make_diff(additions=5, deletions=2, filename="src/utils.py"),
    )
    assert d_override.route == "frontier_merge"
    assert d_override.risk_level == "high"
    assert d_override.resolved_model == "custom-neon"
    assert d_override.resolved_effort == "high"

    # router.enabled=False -> backward-compatible legacy behavior
    legacy_cfg = FactoryConfig(
        target_repo="owner/repo",
        router=RouterConfig(enabled=False),
        external_uat=ExternalUATConfig(enabled=True, provider="antigravity", model="gemini-4-neon", effort="high"),
    )
    d_disabled_pre = evaluate_pre_build_route(
        config=legacy_cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        architect_output=ArchitectOutput(
            files_to_modify=[f"src/m{i}.py" for i in range(10)],
        ),
    )
    assert d_disabled_pre.route == "local_build"

    d_disabled_merge = evaluate_pre_merge_route(
        config=legacy_cfg,
        target_config=target,
        issue=issue,
        metadata=meta,
        changed_files=["src/utils.py"],
        diff_text=_make_diff(additions=5, deletions=2, filename="src/utils.py"),
    )
    assert d_disabled_merge.route == "frontier_merge"
    assert d_disabled_merge.resolved_model == "gemini-4-neon"
    assert d_disabled_merge.consolidated_adversarial_security is False


# ---------------------------------------------------------------------------
# 5. End-to-End Pipeline: Local Auto-Merge (0 Frontier) + System Audit Count
# ---------------------------------------------------------------------------


def test_e2e_local_auto_merge_zero_frontier_and_counts_toward_system_audit(
    factory_config: FactoryConfig,
) -> None:
    factory_config.external_uat = ExternalUATConfig(
        enabled=True,
        run_inline=True,
        auto_merge=True,
        provider="mock",
    )
    factory_config.router = RouterConfig(enabled=True, local_auto_merge_enabled=True)
    factory_config.system_audit.auto_trigger_every_n_merges = 1

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=1,
        title="Add subtract helper",
        body="## Acceptance Criteria\n- [ ] Implementation works and tests pass\n",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    mock_uat = MockExternalUATProvider(options={"decision": "approve"})
    orch = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=_make_happy_gateway(),
        uat_provider=mock_uat,
    )

    summary = orch.run_next()
    assert summary is not None
    assert summary.final_status == StatusLabel.DONE
    assert summary.pr_number is not None

    # 0 Frontier calls made!
    assert len(mock_uat.calls) == 0

    # PR squash-merged, issue closed + status:done, approval comment posted
    assert github._prs[summary.pr_number].state == "merged"
    assert github.get_issue(1).state == "closed"
    assert github.get_issue(1).has_label(StatusLabel.DONE.value)
    assert any(UAT_APPROVAL_MARKER in c.body for c in github._prs[summary.pr_number].comments)

    # Deterministic merge event recorded in AuditStore with 0 Frontier provenance
    events = orch.audit.get_role_events(summary.run_id)
    merge_events = [e for e in events if e["role"] == RoleName.MERGE.value]
    assert len(merge_events) == 1
    assert merge_events[0]["model"] == "deterministic-local-auto-merge"
    assert classify_role_event(merge_events[0]["role"], merge_events[0]["model"]) == (
        "deterministic",
        "merge",
    )

    prov = orch.audit.get_run_provenance(summary.run_id)
    assert prov["frontier_calls"] == 0
    assert prov["badge"] == "local_only"

    # Persisted router_decisions on RunSummary and AuditStore
    assert summary.router_decisions is not None
    assert summary.router_decisions.pre_build is not None
    assert summary.router_decisions.pre_build.route == "local_build"
    assert summary.router_decisions.pre_merge is not None
    assert summary.router_decisions.pre_merge.route == "local_auto_merge"
    assert summary.router_decisions.pre_merge.frontier_tier == "none"

    stored_rd = orch.audit.get_router_decisions(summary.run_id)
    assert stored_rd is not None
    assert stored_rd["pre_merge"]["route"] == "local_auto_merge"

    # Local auto-merge counts toward system_audit.auto_trigger_every_n_merges
    assert orch.audit.count_merged_runs_since("sandbox/calculator") == 1
    assert orch.evaluate_system_audit_trigger(summary) == "periodic"


# ---------------------------------------------------------------------------
# 6. End-to-End Pipeline: Consolidated Adversarial Security + Merge (1 Call)
# ---------------------------------------------------------------------------


def test_e2e_consolidated_adversarial_and_merge_suppresses_duplicate_frontier_call(
    factory_config: FactoryConfig,
) -> None:
    factory_config.external_uat = ExternalUATConfig(
        enabled=True,
        run_inline=True,
        auto_merge=True,
        provider="antigravity",
    )
    factory_config.adversarial_security = AdversarialSecurityConfig(
        enabled=True,
        provider="mock",
    )
    factory_config.router = RouterConfig(
        enabled=True,
        frontier_plan_enabled=False,
        consolidate_adversarial_and_merge=True,
        skip_frontier_test_rerun_when_verified=True,
    )

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=1,
        title="Harden crypto key derivation",
        body="## Acceptance Criteria\n- [ ] Implementation works and tests pass\n",
        labels=[StatusLabel.READY.value, "priority:P0"],
    )

    standalone_adv_calls: list[FrontierTurnRequest] = []

    def adv_handler(req: FrontierTurnRequest) -> FrontierTurnResult:
        standalone_adv_calls.append(req)
        return FrontierTurnResult(
            provider="mock",
            model="mock-adv",
            effort="high",
            payload={"decision": "approve", "summary": "ok", "findings": []},
        )

    mock_uat = MockExternalUATProvider(options={"decision": "approve"})
    orch = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=_make_happy_gateway(
            files_to_modify=["src/crypto/aead.py"],
            risk_surfaces=["crypto"],
            write_path="src/crypto/aead.py",
            write_content="def seal(data: bytes) -> bytes:\n    return data\n",
        ),
        uat_provider=mock_uat,
        adversarial_security_provider=MockFrontierProvider(handler=adv_handler),
    )

    summary = orch.run_next()
    assert summary is not None
    assert summary.final_status == StatusLabel.DONE

    # Standalone pre-Accept Frontier adversarial_security was SUPPRESSED (0 calls!)
    assert len(standalone_adv_calls) == 0

    # Exactly ONE consolidated Frontier Merge call ran at tier `deep`!
    assert len(mock_uat.calls) == 1
    req = mock_uat.calls[0]
    assert req.settings.model == "gemini-4-neon"
    assert req.settings.effort == "high"
    # Consolidated Attacker-Mindset Checklist embedded in Merge prompt
    assert "Consolidated Adversarial Security + Merge Review" in req.prompt
    assert "Attacker-Mindset Cryptographic & Concurrency Checklist" in req.prompt
    # Verified Test CommandEvidence injected so Frontier skips re-running tests
    assert "Verified Deterministic Test Evidence" in req.prompt
    assert "pytest -q" in req.prompt

    # Only 1 Frontier call in provenance (no double-billing!)
    prov = orch.audit.get_run_provenance(summary.run_id)
    assert prov["frontier_calls"] == 1
    assert prov["frontier_calls_by_purpose"]["adversarial_security"] == 0
    assert prov["frontier_calls_by_purpose"]["merge"] == 1


# ---------------------------------------------------------------------------
# 7. End-to-End Pipeline: Pre-Build Auto-Split Creates Local Children
# ---------------------------------------------------------------------------


def test_e2e_pre_build_auto_split_creates_children_and_rewires_dependents(
    factory_config: FactoryConfig,
) -> None:
    factory_config.rescope = RescopeConfig(
        enabled=True,
        run_inline=True,
        auto_apply=True,
        provider="antigravity",
    )
    factory_config.router = RouterConfig(
        enabled=True,
        local_max_files=3,
        auto_split_oversized=True,
        max_split_depth=2,
    )

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=1,
        title="Mega multi-file feature",
        body="## Acceptance Criteria\n- [ ] Build all 6 components\n",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )
    github.create_issue(
        number=2,
        title="Downstream integration",
        body="<!-- vibefab-meta\ndepends_on: [#1]\n-->\n",
        labels=[StatusLabel.READY.value, "priority:P2"],
    )

    rescope_plan = RescopePlan(
        decision="split",
        rationale="Split oversized issue into 2 atomic stories for local execution.",
        children=[
            RescopedChildIssue(
                key="part-a",
                title="Part A: Core model",
                summary="Implement core model.",
                acceptance_criteria=["Core model works"],
            ),
            RescopedChildIssue(
                key="part-b",
                title="Part B: Service wiring",
                summary="Wire service layer.",
                depends_on_keys=["part-a"],
                acceptance_criteria=["Service wiring works"],
            ),
        ],
        terminal_keys=["part-b"],
    )
    rescope_requests: list[RescopeRequest] = []

    def rescope_handler(req: RescopeRequest) -> RescopeRunResult:
        rescope_requests.append(req)
        return RescopeRunResult(
            provider="mock",
            model=req.settings.model,
            effort=req.settings.effort,
            plan=rescope_plan,
            usage=TokenUsage(prompt_tokens=80, completion_tokens=40),
        )

    mock_rescope = MockRescopeProvider(handler=rescope_handler)

    orch = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=_make_happy_gateway(
            files_to_modify=[f"src/vibefab/part_{i}.py" for i in range(6)],
        ),
        rescope_provider=mock_rescope,
    )

    summary = orch.run_next()
    assert summary is not None
    assert summary.router_decisions is not None
    assert summary.router_decisions.pre_build is not None
    assert summary.router_decisions.pre_build.route == "auto_split"
    assert summary.router_decisions.pre_build.frontier_tier == "fast"

    # Rescoper ran at router's resolved `fast` tier (gemini-helium / low), NOT neon/high!
    assert len(rescope_requests) == 1
    assert rescope_requests[0].settings.model == "gemini-helium"
    assert rescope_requests[0].settings.effort == "low"

    # Parent stays OPEN & untouched as status:tracking (not closed upfront, no status:done)
    parent = github.get_issue(1)
    assert parent.state == "open"
    assert parent.has_label(StatusLabel.TRACKING.value)
    assert not parent.has_label(StatusLabel.DONE.value)

    # Children created with status:ready, split_from, split_depth: 1, and native sub-issue links
    child_a = github.get_issue(3)
    child_b = github.get_issue(4)
    assert child_a.has_label(StatusLabel.READY.value)
    assert child_b.has_label(StatusLabel.READY.value)
    assert "split_from: #1" in child_a.body
    assert "split_depth: 1" in child_a.body
    assert compute_split_depth(child_a, parse_issue_metadata(child_a)) == 1
    assert github._sub_issues[1] == [100_003, 100_004]

    # Downstream issue #2 body is untouched and naturally waits on open tracking parent #1
    downstream = github.get_issue(2)
    assert parse_issue_metadata(downstream).depends_on == [1]


# ---------------------------------------------------------------------------
# 8. API Exposure: /api/overview, /api/runs/{run_id}, /api/issues/{n}/lifecycle
# ---------------------------------------------------------------------------


def test_api_exposes_router_decisions_across_overview_runs_and_lifecycle(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        target_repo="owner/demo",
        state_dir=tmp_path / ".vibefab-state",
    )
    github = InMemoryGitHubControlPlane("owner/demo")
    github.create_issue(
        number=42,
        title="Router telemetry test",
        body="Small change",
        labels=[StatusLabel.DONE.value, "priority:P1"],
    )
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    run_id = "issue-42-router-test"
    audit.start_run(
        run_id=run_id,
        issue_number=42,
        issue_title="Router telemetry test",
        is_rework=False,
        branch_name="vibefab/issue-42-router",
        target_repo="owner/demo",
    )
    pre_build = evaluate_pre_build_route(
        config=cfg,
        target_config=TargetRepoConfig(),
        issue=github.get_issue(42),
        metadata=parse_issue_metadata(github.get_issue(42)),
        architect_output=ArchitectOutput(files_to_modify=["src/a.py"]),
    )
    pre_merge = evaluate_pre_merge_route(
        config=cfg,
        target_config=TargetRepoConfig(),
        issue=github.get_issue(42),
        metadata=parse_issue_metadata(github.get_issue(42)),
        changed_files=["src/a.py"],
        diff_text=_make_diff(additions=15, deletions=2, filename="src/a.py"),
    )
    rd = RunRouterDecisions(pre_build=pre_build, pre_merge=pre_merge)
    audit.save_router_decisions(run_id, rd)
    audit.finish_run(
        RunSummary(
            run_id=run_id,
            target_repo="owner/demo",
            issue_number=42,
            issue_title="Router telemetry test",
            is_rework=False,
            final_status=StatusLabel.DONE,
            branch_name="vibefab/issue-42-router",
            router_decisions=rd,
        )
    )

    runtime = FactoryRuntimeManager(config=cfg, github=github, audit=audit)
    # Also simulate an active live run receiving router_decision event
    runtime.handle_pipeline_event(
        {
            "type": "run_started",
            "run_id": "issue-99-live",
            "target_repo": "owner/demo",
            "issue_number": 99,
            "issue_title": "Live issue",
            "branch_name": "vibefab/issue-99-live",
            "is_rework": False,
        }
    )
    runtime.handle_pipeline_event(
        {
            "type": "router_decision",
            "run_id": "issue-99-live",
            "issue_number": 99,
            "phase": "pre_build",
            "decision": pre_build.model_dump(),
        }
    )

    client = TestClient(create_app(runtime))

    # 1. /api/overview exposes router config & active_run.router_decisions
    ov = client.get("/api/overview").json()
    assert ov["router"]["enabled"] is True
    assert ov["router"]["local_auto_merge_enabled"] is True
    assert ov["runtime"]["active_run"]["router_decisions"]["pre_build"]["route"] == "local_build"

    # 2. /api/runs and /api/runs/{run_id} expose persisted router_decisions
    runs_resp = client.get("/api/runs").json()
    matching = [r for r in runs_resp["runs"] if r["run_id"] == run_id]
    assert len(matching) == 1
    assert matching[0]["router_decisions"]["pre_merge"]["route"] == "local_auto_merge"

    detail = client.get(f"/api/runs/{run_id}").json()
    assert detail["router_decisions"]["pre_build"]["route"] == "local_build"
    assert detail["router_decisions"]["pre_merge"]["route"] == "local_auto_merge"
    assert detail["run"]["router_decisions"]["pre_merge"]["frontier_tier"] == "none"

    # 3. /api/issues/{issue_number}/lifecycle exposes per-run and top-level router_decisions
    lifecycle = client.get("/api/issues/42/lifecycle").json()
    assert lifecycle["router_decisions"]["pre_merge"]["route"] == "local_auto_merge"
    assert lifecycle["runs"][0]["router_decisions"]["pre_merge"]["route"] == "local_auto_merge"
    assert ov["router"]["merge_max_tier"] == "deep"
    assert ov["router"]["child_pr_max_merge_tier"] == "deep"


def test_configurable_merge_tier_caps_and_per_issue_overrides() -> None:
    from vibefab.config import FrontierTiersConfig, FrontierTierSpec
    from vibefab.router import cap_frontier_tier

    assert cap_frontier_tier("deep", "standard") == "standard"
    assert cap_frontier_tier("standard", "deep") == "standard"
    assert cap_frontier_tier("deep", "fast") == "fast"

    tiers = FrontierTiersConfig(
        fast=FrontierTierSpec(model="gemini-helium", effort="low"),
        standard=FrontierTierSpec(model="gemini-helium", effort="medium"),
        deep=FrontierTierSpec(model="gemini-4-neon", effort="high"),
    )
    target = TargetRepoConfig(
        adversarial_security_paths=["crates/veil-crypto/**", "crates/veil-server/**"],
        protected_paths=["migrations/**"],
    )

    # 1. `child_pr_max_merge_tier: standard` caps high-risk child PRs & [Fix] follow-ups at Helium
    #    while keeping unsplit top-level User Stories at Neon (`deep`).
    cfg_child_cap = FactoryConfig(
        target_repo="owner/veil",
        router=RouterConfig(
            enabled=True,
            merge_max_tier="deep",
            child_pr_max_merge_tier="standard",
            consolidate_adversarial_and_merge=True,
            frontier_tiers=tiers,
        ),
        external_uat=ExternalUATConfig(enabled=True, provider="antigravity"),
    )

    child_issue = GitHubIssue(
        number=39,
        title="[Story] Client Trust Pin Stores",
        body="<!-- vibefab-meta\nsplit_from: #15\nsplit_depth: 1\n-->\nCrypto verification.",
    )
    d_child = evaluate_pre_merge_route(
        config=cfg_child_cap,
        target_config=target,
        issue=child_issue,
        metadata=parse_issue_metadata(child_issue),
        changed_files=["crates/veil-crypto/src/verify.rs"],
        diff_text=_make_diff(additions=80, deletions=10, filename="crates/veil-crypto/src/verify.rs"),
    )
    assert d_child.route == "frontier_merge"
    assert d_child.risk_level == "high"
    assert d_child.frontier_tier == "standard"
    assert d_child.resolved_model == "gemini-helium"
    assert d_child.resolved_effort == "medium"
    assert d_child.consolidated_adversarial_security is True
    assert any("Capped child PR Merge review at standard tier" in r for r in d_child.reasons)

    followup_issue = GitHubIssue(
        number=56,
        title="[Fix] Wire KeyVault HTTP",
        body="<!-- vibefab-meta\nparent_acceptance_followup: true\n-->\nFix route.",
    )
    d_followup = evaluate_pre_merge_route(
        config=cfg_child_cap,
        target_config=target,
        issue=followup_issue,
        metadata=parse_issue_metadata(followup_issue),
        changed_files=["crates/veil-server/src/http.rs"],
        diff_text=_make_diff(additions=40, deletions=5, filename="crates/veil-server/src/http.rs"),
    )
    assert d_followup.frontier_tier == "standard"
    assert d_followup.resolved_model == "gemini-helium"

    top_level_story = GitHubIssue(
        number=90,
        title="[User Story] Standalone Crypto Feature",
        body="Standalone story with no parent.",
    )
    d_top = evaluate_pre_merge_route(
        config=cfg_child_cap,
        target_config=target,
        issue=top_level_story,
        metadata=parse_issue_metadata(top_level_story),
        changed_files=["crates/veil-crypto/src/aead.rs"],
        diff_text=_make_diff(additions=60, deletions=0, filename="crates/veil-crypto/src/aead.rs"),
    )
    assert d_top.frontier_tier == "deep"
    assert d_top.resolved_model == "gemini-4-neon"
    assert d_top.resolved_effort == "high"

    # 2. Global `merge_max_tier: standard` caps ALL per-issue PRs (including top-level and Round 2 retry)
    cfg_global_cap = FactoryConfig(
        target_repo="owner/veil",
        router=RouterConfig(
            enabled=True,
            merge_max_tier="standard",
            child_pr_max_merge_tier="deep",
            escalate_tier_on_retry=True,
            frontier_tiers=tiers,
        ),
        external_uat=ExternalUATConfig(enabled=True, provider="antigravity"),
    )
    d_global_high = evaluate_pre_merge_route(
        config=cfg_global_cap,
        target_config=target,
        issue=top_level_story,
        metadata=parse_issue_metadata(top_level_story),
        changed_files=["crates/veil-crypto/src/aead.rs"],
        diff_text=_make_diff(additions=60, deletions=0, filename="crates/veil-crypto/src/aead.rs"),
    )
    assert d_global_high.frontier_tier == "standard"
    assert d_global_high.resolved_model == "gemini-helium"

    d_global_retry = evaluate_pre_merge_route(
        config=cfg_global_cap,
        target_config=target,
        issue=top_level_story,
        metadata=parse_issue_metadata(top_level_story),
        changed_files=["migrations/0003_keys.sql"],
        diff_text=_make_diff(additions=20, deletions=0, filename="migrations/0003_keys.sql"),
        merge_round=2,
    )
    assert d_global_retry.frontier_tier == "standard"
    assert d_global_retry.resolved_model == "gemini-helium"

    # 3. Per-issue `merge-tier:deep` label bypasses both `child_pr_max_merge_tier` and `merge_max_tier`!
    override_child = GitHubIssue(
        number=57,
        title="[Story] Critical Key Rotation",
        labels=["merge-tier:deep"],
        body="<!-- vibefab-meta\nsplit_from: #15\n-->\nForce Neon on this child PR.",
    )
    d_override_up = evaluate_pre_merge_route(
        config=cfg_global_cap,
        target_config=target,
        issue=override_child,
        metadata=parse_issue_metadata(override_child),
        changed_files=["crates/veil-crypto/src/rotate.rs"],
        diff_text=_make_diff(additions=40, deletions=0, filename="crates/veil-crypto/src/rotate.rs"),
    )
    assert d_override_up.route == "frontier_merge"
    assert d_override_up.frontier_tier == "deep"
    assert d_override_up.resolved_model == "gemini-4-neon"
    assert d_override_up.resolved_effort == "high"
    assert d_override_up.consolidated_adversarial_security is True

    # 4. Per-issue downward override (`Merge Tier: fast` in body) overrides high-risk path down to `fast`
    downgrade_issue = GitHubIssue(
        number=58,
        title="Comment cleanup in crypto",
        body="Merge Tier: fast\nDocs/comment cleanup only.",
    )
    d_override_down = evaluate_pre_merge_route(
        config=cfg_child_cap,
        target_config=target,
        issue=downgrade_issue,
        metadata=parse_issue_metadata(downgrade_issue),
        changed_files=["crates/veil-crypto/src/lib.rs"],
        diff_text=_make_diff(additions=5, deletions=2, filename="crates/veil-crypto/src/lib.rs"),
    )
    assert d_override_down.frontier_tier == "fast"
    assert d_override_down.resolved_model == "gemini-helium"
    assert d_override_down.resolved_effort == "low"
