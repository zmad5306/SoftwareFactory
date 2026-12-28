"""Tests for deterministic specialist reviewer routing and protected_paths matching."""

from __future__ import annotations

from software_factory.config import TargetRepoConfig
from software_factory.models import RoleName
from software_factory.routing import find_protected_paths_hit, plan_specialist_reviews


def test_plain_backend_change_runs_only_code_reviewer() -> None:
    protected = TargetRepoConfig().protected_paths
    plan = plan_specialist_reviews(
        changed_files=["calculator.py", "test_calculator.py"],
        protected_paths=protected,
    )
    assert plan.reviewers == [RoleName.CODE_REVIEWER]
    assert plan.protected_paths_hit == []


def test_protected_paths_and_security_files_trigger_security_reviewer() -> None:
    protected = TargetRepoConfig().protected_paths
    plan = plan_specialist_reviews(
        changed_files=[
            ".github/workflows/ci.yml",
            "src/auth/tokens.py",
            "migrations/0002_add_users.sql",
        ],
        protected_paths=protected,
    )
    assert plan.reviewers == [RoleName.CODE_REVIEWER, RoleName.SECURITY_REVIEWER]
    assert plan.protected_paths_hit == [
        ".github/workflows/ci.yml",
        "migrations/0002_add_users.sql",
        "src/auth/tokens.py",
    ]


def test_ui_files_trigger_ux_ui_reviewer() -> None:
    protected = TargetRepoConfig().protected_paths
    plan = plan_specialist_reviews(
        changed_files=["web/components/Modal.tsx", "web/styles/theme.css"],
        protected_paths=protected,
    )
    assert plan.reviewers == [RoleName.CODE_REVIEWER, RoleName.UX_UI_REVIEWER]
    assert plan.protected_paths_hit == []


def test_architect_risk_surfaces_trigger_specialists_even_for_generic_paths() -> None:
    plan = plan_specialist_reviews(
        changed_files=["app/handler.py"],
        protected_paths=[],
        architect_risk_surfaces=["security", "ui"],
    )
    assert plan.reviewers == [
        RoleName.CODE_REVIEWER,
        RoleName.SECURITY_REVIEWER,
        RoleName.UX_UI_REVIEWER,
    ]


def test_custom_protected_paths_glob_matching() -> None:
    hits = find_protected_paths_hit(
        changed_files=["scripts/prerender.py", "Dockerfile.prod", "src/utils.py"],
        protected_paths=["scripts/prerender.py", "Dockerfile*"],
    )
    assert hits == ["Dockerfile.prod", "scripts/prerender.py"]
