"""Tests for plain-English live iteration summary generation and issue origin metadata."""

from __future__ import annotations

from pathlib import Path

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig
from vibefab.graph import _extract_rework_context_with_source
from vibefab.models import GitHubIssue, IssueComment, PullRequestInfo
from vibefab.rescope.executor import (
    _render_followup_sub_issue_body,
    is_parent_acceptance_followup,
    parse_split_from,
)
from vibefab.rescope.models import ParentAcceptanceGap
from vibefab.ui.board import build_board_payload
from vibefab.ui.runtime import FactoryRuntimeManager, build_iteration_summary


def test_is_parent_acceptance_followup_detects_meta_flag_and_body_fallback() -> None:
    parent = GitHubIssue(number=40, title="Auth Refresh Story", body="Parent story body")
    gap = ParentAcceptanceGap(
        title="Wire refresh token rotation",
        summary="Token rotation is missing on 401 retry.",
        acceptance_criteria=["Rotate refresh token on 401 response."],
    )
    rendered_body = _render_followup_sub_issue_body(parent, gap)
    followup_issue = GitHubIssue(
        number=58,
        title="[Fix] Wire refresh token rotation",
        body=rendered_body,
    )
    assert parse_split_from(followup_issue) == 40
    assert is_parent_acceptance_followup(followup_issue) is True

    # Legacy follow-up body without explicit YAML flag still matches blockquote.
    legacy_followup = GitHubIssue(
        number=59,
        title="[Fix] Legacy gap",
        body=(
            "<!-- vibefab-meta\nsplit_from: #40\n-->\n\n"
            "> Follow-up integration/acceptance fix for parent story #40 (`Auth Refresh Story`)\n"
        ),
    )
    assert is_parent_acceptance_followup(legacy_followup) is True

    regular_split = GitHubIssue(
        number=41,
        title="[Task] Implement token store",
        body="<!-- vibefab-meta\nsplit_from: #40\n-->\n\nImplement token store.",
    )
    assert parse_split_from(regular_split) == 40
    assert is_parent_acceptance_followup(regular_split) is False


def test_extract_rework_context_with_source_classifies_merge_gate_ci_and_human() -> None:
    issue = GitHubIssue(number=42, title="OAuth refresh", body="Add OAuth refresh")

    merge_pr = PullRequestInfo(
        number=91,
        title="Fix #42",
        head_branch="vibefab/issue-42",
        comments=[
            IssueComment(
                id=1,
                author="vibefab-bot",
                body=(
                    "<!-- vibefab-external-uat -->\n"
                    "<!-- vibefab-uat-rejected -->\n"
                    "### External UAT Verdict — **CHANGES REQUESTED**\n\n"
                    "#### Summary\n"
                    "Handle empty refresh tokens cleanly without crashing.\n"
                ),
            )
        ],
    )
    summary, detail, source = _extract_rework_context_with_source(issue, merge_pr)
    assert source == "merge_gate"
    assert "Handle empty refresh tokens" in summary
    assert "External UAT Verdict" in detail

    ci_pr = PullRequestInfo(
        number=92,
        title="Fix #42",
        head_branch="vibefab/issue-42",
        comments=[
            IssueComment(
                id=2,
                author="vibefab-bot",
                body=(
                    "<!-- vibefab-external-uat -->\n"
                    "<!-- vibefab-uat-rejected -->\n"
                    "### Local Auto-Merge Blocked — **CHANGES REQUESTED (CI Failed)**\n"
                    "Local Auto-Merge blocked: GitHub CI check(s) failed on PR #92 (pytest).\n"
                ),
            )
        ],
    )
    _, _, ci_source = _extract_rework_context_with_source(issue, ci_pr)
    assert ci_source == "ci_failed"

    human_pr = PullRequestInfo(
        number=93,
        title="Fix #42",
        head_branch="vibefab/issue-42",
        comments=[
            IssueComment(
                id=3,
                author="alice",
                body="Please add a timeout to the HTTP client call.",
            )
        ],
    )
    h_summary, _, h_source = _extract_rework_context_with_source(issue, human_pr)
    assert h_source == "human_review"
    assert "Please add a timeout" in h_summary


def test_build_iteration_summary_covers_initial_rework_and_followup_scenarios() -> None:
    initial = build_iteration_summary(
        {
            "run_id": "issue-42-1",
            "issue_number": 42,
            "is_rework": False,
            "current_stage": "build",
            "active_tier": "local",
            "rework_events": [],
        }
    )
    assert initial == "Implementing changes locally."

    followup = build_iteration_summary(
        {
            "run_id": "issue-58-1",
            "issue_number": 58,
            "split_from": 40,
            "is_parent_acceptance_followup": True,
            "is_rework": False,
            "current_stage": "build",
            "rework_events": [],
        }
    )
    assert followup == "Follow-up from story #40 — implementing changes locally."

    lint_retry = build_iteration_summary(
        {
            "run_id": "issue-39-1",
            "issue_number": 39,
            "split_from": 15,
            "is_rework": False,
            "current_stage": "build",
            "rework_events": [
                {
                    "is_dev_retry": True,
                    "rejecting_gate": "build_verification",
                    "summary": "lint failed (exit 101) — error: unused import: `Signer`",
                    "feedback": "Command `cargo clippy` failed (exit 101)",
                }
            ],
        }
    )
    assert lint_retry == "Fixing failed lint checks."

    post_lint_review = build_iteration_summary(
        {
            "run_id": "issue-39-1",
            "issue_number": 39,
            "split_from": 15,
            "is_rework": False,
            "current_stage": "review",
            "rework_events": [
                {
                    "is_dev_retry": True,
                    "rejecting_gate": "build_verification",
                    "summary": "lint failed (exit 101) — error: unused import: `Signer`",
                    "feedback": "Command `cargo clippy` failed (exit 101)",
                }
            ],
        }
    )
    assert post_lint_review == "Reviewing changes."

    failed_tests = build_iteration_summary(
        {
            "run_id": "issue-42-1",
            "issue_number": 42,
            "is_rework": False,
            "current_stage": "build",
            "rework_events": [
                {
                    "rejecting_gate": "test",
                    "summary": "pytest failed (exit 1)",
                    "feedback": "Command `pytest` failed (exit 1)",
                }
            ],
        }
    )
    assert failed_tests == "Fixing failed tests."

    failed_ac = build_iteration_summary(
        {
            "run_id": "issue-42-1",
            "issue_number": 42,
            "is_rework": False,
            "current_stage": "build",
            "rework_events": [
                {
                    "rejecting_gate": "accept",
                    "summary": "Retry backoff missing for HTTP 429",
                    "feedback": "[Accept Rejected] Retry backoff missing for HTTP 429",
                }
            ],
        }
    )
    assert failed_ac == "Addressing acceptance feedback."

    pr_rework = build_iteration_summary(
        {
            "run_id": "issue-42-2",
            "issue_number": 42,
            "is_rework": True,
            "existing_pr_number": 91,
            "rework_source": "merge_gate",
            "rework_reason_summary": "Handle empty token state cleanly.",
            "current_stage": "build",
            "rework_events": [],
        }
    )
    assert pr_rework == "Addressing Merge gate feedback on PR #91."


def test_runtime_updates_iteration_summary_across_live_pipeline_events(tmp_path: Path) -> None:
    cfg = FactoryConfig(target_repo="org/repo", state_dir=tmp_path / "state")
    audit = AuditStore(cfg.audit_db_path, cfg.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=cfg, audit=audit, demo_mode=True)

    runtime.handle_pipeline_event(
        {
            "type": "workspace_prep",
            "run_id": "issue-58-abc",
            "issue_number": 58,
            "issue_title": "[Fix] Wire token rotation",
            "branch_name": "vibefab/issue-58-fix",
            "is_rework": False,
            "split_from": 40,
            "is_parent_acceptance_followup": True,
            "phase": "preparing_worktree",
            "message": "Preparing isolated git worktree...",
        }
    )
    state1 = runtime.get_runtime_state()
    assert state1["active_run"] is not None
    assert (
        state1["active_run"]["iteration_summary"]
        == "Follow-up from story #40 — setting up workspace."
    )

    runtime.handle_pipeline_event(
        {
            "type": "stage_started",
            "run_id": "issue-58-abc",
            "stage": "build",
        }
    )
    runtime.handle_pipeline_event(
        {
            "type": "rework_triggered",
            "run_id": "issue-58-abc",
            "rework_cycles": 1,
            "rejecting_gate": "test",
            "summary": "pytest failed (exit 1)",
            "feedback": "Command `pytest` failed (exit 1)",
        }
    )
    state2 = runtime.get_runtime_state()
    assert state2["active_run"] is not None
    assert state2["active_run"]["iteration_summary"] == "Fixing failed tests."

    runtime.handle_pipeline_event(
        {
            "type": "parent_acceptance_started",
            "run_id": "issue-58-abc",
            "parent_issue": 40,
            "parent_title": "Auth Refresh Story",
            "provider": "claude",
            "model": "sonnet",
        }
    )
    state3 = runtime.get_runtime_state()
    assert state3["active_run"] is not None
    assert state3["active_run"]["iteration_summary"] == "Running final story checks on #40."


def test_board_payload_exposes_is_parent_acceptance_followup(tmp_path: Path) -> None:
    audit = AuditStore(tmp_path / "audit.db", tmp_path / "artifacts")
    parent = GitHubIssue(
        number=40,
        title="Auth Refresh Story",
        labels=["status:tracking"],
    )
    followup = GitHubIssue(
        number=58,
        title="[Fix] Wire refresh token rotation",
        body=(
            "<!-- vibefab-meta\n"
            "depends_on: []\n"
            "split_from: #40\n"
            "parent_acceptance_followup: true\n"
            "-->\n\nFix gap."
        ),
        labels=["status:ready"],
    )
    payload = build_board_payload(
        issues=[parent, followup],
        open_prs=[],
        audit=audit,
        target_repo="org/repo",
    )
    by_num = {i["number"]: i for i in payload["issues"]}
    assert by_num[58]["split_from"] == 40
    assert by_num[58]["is_parent_acceptance_followup"] is True
    assert by_num[40]["is_parent_acceptance_followup"] is False
