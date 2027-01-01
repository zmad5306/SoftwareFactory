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


def test_rework_run_reuses_persisted_rework_plan_even_when_force_rework_true(
    factory_config: FactoryConfig,
) -> None:
    """Daemon dispatches `status:changes-requested` issues via `run_issue(..., force_rework=True)`.
    Resuming the same rework with unchanged PR feedback must reuse the persisted rework Plan
    instead of re-planning a moving target, while a new PR comment invalidates it automatically."""
    factory_config.router.enabled = True
    factory_config.router.cache_plans = True
    factory_config.router.frontier_plan_enabled = False
    factory_config.guardrails.max_build_retries_per_step = 1
    factory_config.fallback.enabled = False
    factory_config.self_heal.enabled = False

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=39,
        title="Harden pre-decrypt gate",
        body="## Acceptance Criteria\n- [ ] Gate passes\n",
        labels=[StatusLabel.CHANGES_REQUESTED.value, "priority:P0"],
    )
    pr = github.open_or_update_pr(
        head_branch="vibefab/issue-39-harden-pre-decrypt-gate",
        base_branch="main",
        title="[Factory #39] Harden pre-decrypt gate",
        body="PR body",
    )
    github.add_pr_comment(pr.number, "Fix finding A in calculator.py")

    local_plan_calls = 0

    def failing_build_handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal local_plan_calls
        if role == RoleName.PLAN:
            local_plan_calls += 1
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Address finding A",
                    "files_to_modify": ["calculator.py"],
                    "test_plan": ["pytest -q"],
                }
            )
        if role == RoleName.BUILD:
            raise RuntimeError("simulated interruption before build completes")
        raise AssertionError(f"Unexpected role {role}")

    # Run 1: generates and caches rework plan, then fails in Build
    orch1 = FactoryOrchestrator(
        factory_config,
        github=github,
        gateway=ScriptedGateway(failing_build_handler),
    )
    res1 = orch1.run_issue(39, force_rework=True)
    assert res1.final_status == StatusLabel.NEEDS_HUMAN
    assert local_plan_calls == 1

    # Run 2: requeued as CHANGES_REQUESTED with force_rework=True -> MUST hit cached rework Plan!
    github.set_status_label(39, StatusLabel.CHANGES_REQUESTED)
    events_run2: list[dict[str, Any]] = []
    orch2 = FactoryOrchestrator(
        factory_config,
        github=github,
        gateway=ScriptedGateway(failing_build_handler),
        on_event=events_run2.append,
    )
    res2 = orch2.run_issue(39, force_rework=True)
    assert res2.final_status == StatusLabel.NEEDS_HUMAN
    assert local_plan_calls == 1, "Rework resume should reuse cached Plan when PR feedback is unchanged"
    assert any(e.get("type") == "plan_cache_hit" for e in events_run2)

    # Run 3: new PR review comment arrives -> fingerprint changes -> cache invalidates organically!
    github.add_pr_comment(pr.number, "Also fix finding B in calculator.py")
    github.set_status_label(39, StatusLabel.CHANGES_REQUESTED)
    orch3 = FactoryOrchestrator(
        factory_config,
        github=github,
        gateway=ScriptedGateway(failing_build_handler),
    )
    orch3.run_issue(39, force_rework=True)
    assert local_plan_calls == 2


def test_rework_workspace_preserves_local_wip_and_step_checkpoints_ahead_of_remote(
    tmp_path: Path,
) -> None:
    """When `is_rework=True` and the local PR branch has unpushed `VibeFab-Build-Step:` or
    `wip: checkpoint` commits strictly ahead of `origin/<branch>`, `prepare_issue_workspace`
    must preserve them instead of resetting to `origin/<branch>`."""
    import subprocess

    from vibefab.workspace.base import WIP_CHECKPOINT_COMMIT_PREFIX
    from vibefab.workspace.git_worktree import GitWorktreeRunner

    bare = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@local"], cwd=seed, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=seed, check=True)
    (seed / "app.py").write_text("v = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=seed, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed, check=True, capture_output=True)

    branch = "vibefab/issue-39-rework"
    runner = GitWorktreeRunner(clone_url=str(bare), workspaces_dir=tmp_path / "ws")

    # 1. Initial PR commit pushed to origin
    h1 = runner.prepare_issue_workspace(39, branch, base_branch="main", is_rework=False)
    (h1.worktree_path / "app.py").write_text("v = 2\n", encoding="utf-8")
    assert runner.commit_all(h1, "feat: initial PR commit")
    runner.push_branch(h1)
    runner.cleanup_workspace(h1)

    # 2. Rework run creates local step checkpoint + WIP escalation commit (unpushed!)
    h2 = runner.prepare_issue_workspace(39, branch, base_branch="main", is_rework=True)
    (h2.worktree_path / "step1.py").write_text("hardened = True\n", encoding="utf-8")
    assert runner.commit_all(h2, "wip(step-1/3): Harden pin file\n\nVibeFab-Build-Step: step-1")
    (h2.worktree_path / "app.py").write_text("v = 3  # frontier unblock work\n", encoding="utf-8")
    assert runner.commit_all(h2, f"{WIP_CHECKPOINT_COMMIT_PREFIX} before escalation")
    runner.cleanup_workspace(h2)

    # 3. Resumed rework run MUST preserve both local checkpoints!
    h3 = runner.prepare_issue_workspace(39, branch, base_branch="main", is_rework=True)
    assert (h3.worktree_path / "step1.py").read_text(encoding="utf-8") == "hardened = True\n"
    assert (h3.worktree_path / "app.py").read_text(encoding="utf-8") == "v = 3  # frontier unblock work\n"
    runner.cleanup_workspace(h3)

    # 4. If origin/<branch> advances externally (diverged), rework safely resets to origin/<branch>
    subprocess.run(["git", "fetch", "origin"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-b", branch, f"origin/{branch}"], cwd=seed, check=True, capture_output=True)
    (seed / "app.py").write_text("v = 99  # human push on PR\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=seed, check=True)
    subprocess.run(["git", "commit", "-m", "human edit"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", branch], cwd=seed, check=True, capture_output=True)

    h4 = runner.prepare_issue_workspace(39, branch, base_branch="main", is_rework=True)
    assert (h4.worktree_path / "app.py").read_text(encoding="utf-8") == "v = 99  # human push on PR\n"
    assert not (h4.worktree_path / "step1.py").exists()
