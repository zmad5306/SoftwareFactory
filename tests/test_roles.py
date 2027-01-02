"""Unit tests for role prompt calibration, standing lessons injection, and Code Review minor-only guard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response

from vibefab.config import FactoryConfig, TargetRepoConfig
from vibefab.graph import apply_code_review_minor_only_guard
from vibefab.lessons import STANDING_LESSONS_HEADING, StandingLesson, save_repo_lessons
from vibefab.models import (
    ArchitectOutput,
    CodeReviewFinding,
    CodeReviewOutput,
    GitHubIssue,
    ParsedIssueMetadata,
    ProductOwnerOutput,
    RoleName,
)
from vibefab.roles.prompts import ROLE_SYSTEM_PROMPTS
from vibefab.roles.runner import (
    run_architect,
    run_developer,
    run_specialist_reviewer,
)
from vibefab.safety import CostBudgetTracker
from vibefab.workspace.git_worktree import GitWorktreeRunner


def test_code_review_and_security_review_system_prompt_parity() -> None:
    code_prompt = ROLE_SYSTEM_PROMPTS[RoleName.CODE_REVIEW]
    assert "minor" in code_prompt
    assert "critical" in code_prompt and "major" in code_prompt
    assert 'decision="approve"' in code_prompt
    assert "#[cfg(" in code_prompt
    assert "Acceptance Criteria" in code_prompt

    sec_prompt = ROLE_SYSTEM_PROMPTS[RoleName.SECURITY_REVIEW]
    assert "Merge-Gate Adversarial Parity Checklist" in sec_prompt
    assert "TOCTOU" in sec_prompt and ".await" in sec_prompt
    assert "Unbounded" in sec_prompt and "DoS" in sec_prompt
    assert "redirect" in sec_prompt.lower() and "SSRF" in sec_prompt
    assert "Replay" in sec_prompt and "revocation" in sec_prompt and "superseded" in sec_prompt
    assert "Fail-open" in sec_prompt


def test_standing_lessons_injected_into_plan_build_and_security_review_only(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, _ = disposable_repo
    factory_config.repo_clone_url = str(origin)
    save_repo_lessons(
        factory_config.state_dir,
        factory_config.target_repo,
        [
            StandingLesson(
                id="les-toctou",
                category="security_concurrency",
                pattern_key="toctou_await_race",
                rule="Avoid TOCTOU check-then-act races across .await boundaries.",
                occurrences=4,
                last_seen="2027-01-02T12:00:00+00:00",
                sources=["merge_gate"],
            )
        ],
    )

    workspace = GitWorktreeRunner(
        clone_url=str(origin),
        workspaces_dir=factory_config.workspaces_dir,
    )
    handle = workspace.prepare_issue_workspace(issue_number=42, branch_name="vibefab/issue-42")
    try:
        # Also include a checked-in .vibefab/lessons.md rule to verify merge + injection
        (handle.worktree_path / ".vibefab").mkdir(parents=True, exist_ok=True)
        (handle.worktree_path / ".vibefab" / "lessons.md").write_text(
            "- [cross_platform_cfg] Keep Windows/Unix #[cfg] imports strictly matched.\n",
            encoding="utf-8",
        )
        target_cfg = TargetRepoConfig.load_or_detect(handle.worktree_path)
        target_cfg.commands.test = ""
        target_cfg.commands.lint = ""
        issue = GitHubIssue(number=42, title="Harden auth", body="Implement auth check.")
        meta = ParsedIssueMetadata(acceptance_criteria=["Reject invalid tokens"])
        po_out = ProductOwnerOutput(
            decision="proceed",
            summary="Harden auth",
            acceptance_criteria=["Reject invalid tokens"],
        )
        arch_out = ArchitectOutput(
            decision="proceed",
            plan_summary="Update calculator.py",
            files_to_modify=["calculator.py"],
            test_plan=["pytest -q"],
            risk_surfaces=["security", "auth"],
        )

        captured: dict[RoleName, tuple[str, str]] = {}

        def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> Any:
            captured[role] = (str(messages[0]["content"]), str(messages[1]["content"]))
            if role == RoleName.PLAN:
                return json_response(arch_out.model_dump())
            if role == RoleName.BUILD:
                # Touch calculator.py so zero-edit guard passes
                (handle.worktree_path / "calculator.py").write_text(
                    "def add(a: int, b: int) -> int:\n    return a + b\n# hardened\n",
                    encoding="utf-8",
                )
                return json_response(
                    {
                        "summary": "Updated calculator.py",
                        "files_changed": ["calculator.py"],
                        "conflicts_resolved": False,
                        "local_checks_passed": True,
                        "notes": "",
                    }
                )
            return json_response({"decision": "approve", "summary": "ok", "findings": []})

        gw = ScriptedGateway(handler)
        budget = CostBudgetTracker(factory_config.guardrails)

        run_architect(
            gateway=gw,
            config=factory_config,
            workspace=workspace,
            handle=handle,
            target_config=target_cfg,
            issue=issue,
            metadata=meta,
            po_output=po_out,
            existing_pr=None,
            conflict_info=None,
            is_rework=False,
            budget=budget,
        )
        run_developer(
            gateway=gw,
            config=factory_config,
            workspace=workspace,
            handle=handle,
            target_config=target_cfg,
            issue=issue,
            po_output=po_out,
            architect_output=arch_out,
            conflict_info=None,
            rework_feedback="",
            rework_cycle=0,
            budget=budget,
        )
        run_specialist_reviewer(
            role=RoleName.SECURITY_REVIEW,
            gateway=gw,
            config=factory_config,
            workspace=workspace,
            handle=handle,
            issue=issue,
            po_output=po_out,
            architect_output=arch_out,
            budget=budget,
        )
        run_specialist_reviewer(
            role=RoleName.CODE_REVIEW,
            gateway=gw,
            config=factory_config,
            workspace=workspace,
            handle=handle,
            issue=issue,
            po_output=po_out,
            architect_output=arch_out,
            budget=budget,
        )

        # Plan, Build, and Security Review get standing lessons in USER prompt (never SYSTEM prompt)
        for role in (RoleName.PLAN, RoleName.BUILD, RoleName.SECURITY_REVIEW):
            sys_prompt, user_prompt = captured[role]
            assert STANDING_LESSONS_HEADING not in sys_prompt
            assert STANDING_LESSONS_HEADING in user_prompt
            assert "Avoid TOCTOU check-then-act races across .await boundaries." in user_prompt
            assert "Keep Windows/Unix #[cfg] imports strictly matched." in user_prompt

        # Code Review stays focused without dynamic lessons bloat
        assert STANDING_LESSONS_HEADING not in captured[RoleName.CODE_REVIEW][1]
    finally:
        workspace.cleanup_workspace(handle)


def test_apply_code_review_minor_only_guard() -> None:
    minor_only = CodeReviewOutput(
        decision="reject",
        summary="Rename helper variable",
        findings=[
            CodeReviewFinding(
                severity="minor",
                file="src/app.py",
                line=12,
                message="Prefer snake_case variable name",
                suggestion="Rename xVal to x_val",
            )
        ],
    )
    assert apply_code_review_minor_only_guard(minor_only, issue_number=10) is True
    assert minor_only.decision == "approve"
    assert len(minor_only.findings) == 1  # preserved for observability
    assert "minor-only" in minor_only.summary

    mixed = CodeReviewOutput(
        decision="reject",
        summary="Bug and style nit",
        findings=[
            CodeReviewFinding(severity="minor", file="src/app.py", line=12, message="Nit"),
            CodeReviewFinding(severity="major", file="src/app.py", line=20, message="Null deref"),
        ],
    )
    assert apply_code_review_minor_only_guard(mixed, issue_number=10) is False
    assert mixed.decision == "reject"

    critical_only = CodeReviewOutput(
        decision="reject",
        summary="Critical bug",
        findings=[
            CodeReviewFinding(severity="critical", file="src/app.py", line=5, message="Data loss"),
        ],
    )
    assert apply_code_review_minor_only_guard(critical_only, issue_number=10) is False
    assert critical_only.decision == "reject"

    # Empty findings or unresolved conflicts must NOT auto-approve
    empty_reject = CodeReviewOutput(decision="reject", summary="Missing unit tests", findings=[])
    assert apply_code_review_minor_only_guard(empty_reject, issue_number=10) is False
    assert empty_reject.decision == "reject"

    conflict_minor = CodeReviewOutput(
        decision="reject",
        summary="Unresolved conflict",
        findings=[CodeReviewFinding(severity="minor", file="src/app.py", line=1, message="Nit")],
    )
    assert (
        apply_code_review_minor_only_guard(
            conflict_minor, issue_number=10, has_unresolved_conflicts=True
        )
        is False
    )
    assert conflict_minor.decision == "reject"
