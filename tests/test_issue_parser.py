"""Tests for hybrid GitHub issue metadata parsing."""

from __future__ import annotations

from vibefab.issue_parser import branch_name_for_issue, parse_issue_metadata
from vibefab.models import GitHubIssue, Priority


def test_parse_factory_meta_priority_labels_and_ac() -> None:
    issue = GitHubIssue(
        number=18,
        title="Add JWT Auth Middleware!",
        labels=["status:ready", "priority:P1"],
        body="""<!-- factory-meta
depends_on: [#12, #15]
component: auth
-->

## Summary
Protect routes using JWT tokens.

## Acceptance Criteria
- [ ] Reject missing bearer header with HTTP 401
- [x] Attach decoded user claims to request context
- Unit tests cover expired and malformed tokens

## Notes
Depends on #15 and #18 (self-reference ignored).
""",
    )
    meta = parse_issue_metadata(issue)
    assert meta.priority == Priority.P1
    assert meta.depends_on == [12, 15]
    assert meta.extra == {"component": "auth"}
    assert meta.acceptance_criteria == [
        "Reject missing bearer header with HTTP 401",
        "Attach decoded user claims to request context",
        "Unit tests cover expired and malformed tokens",
    ]


def test_parse_plain_markdown_dependencies_and_default_priority() -> None:
    issue = GitHubIssue(
        number=20,
        title="Build dashboard",
        labels=["status:ready"],
        body="Depends on: #4, #7\nBlocked by: #9\n",
    )
    meta = parse_issue_metadata(issue)
    assert meta.priority == Priority.P2
    assert meta.depends_on == [4, 7, 9]


def test_parse_vibefab_meta_block() -> None:
    issue = GitHubIssue(
        number=21,
        title="Add caching",
        labels=["status:ready", "priority:P0"],
        body="<!-- vibefab-meta\ndepends_on: [#3, #5]\ncomponent: cache\n-->\n",
    )
    meta = parse_issue_metadata(issue)
    assert meta.priority == Priority.P0
    assert meta.depends_on == [3, 5]
    assert meta.extra == {"component": "cache"}


def test_branch_name_slugification() -> None:
    assert branch_name_for_issue(42, "Add OAuth2 / PKCE Login Flow!") == (
        "vibefab/issue-42-add-oauth2-pkce-login-flow"
    )


def test_parse_merge_tier_override_precedence_and_validation() -> None:
    # 1. Plain markdown line
    issue_md = GitHubIssue(
        number=50,
        title="Scoped PR",
        body="Merge Tier: standard\n",
    )
    meta_md = parse_issue_metadata(issue_md)
    assert meta_md.uat.tier == "standard"
    assert meta_md.uat.has_overrides is True

    # 2. Structured meta overrides plain markdown line; nested `merge.tier` works
    issue_meta = GitHubIssue(
        number=51,
        title="Meta tier",
        body=(
            "<!-- vibefab-meta\n"
            "merge:\n"
            "  tier: deep\n"
            "-->\n"
            "Merge Tier: fast\n"
        ),
    )
    meta_block = parse_issue_metadata(issue_meta)
    assert meta_block.uat.tier == "deep"

    # 3. GitHub label (`merge-tier:*`) wins over both meta block and markdown line
    issue_label = GitHubIssue(
        number=52,
        title="Label override",
        labels=["merge-tier:fast"],
        body="<!-- vibefab-meta\nmerge_tier: deep\n-->\nMerge Tier: standard\n",
    )
    meta_label = parse_issue_metadata(issue_label)
    assert meta_label.uat.tier == "fast"

    # 4. Unknown tier value is ignored safely without raising
    issue_bad = GitHubIssue(
        number=53,
        title="Bad tier",
        labels=["merge-tier:ultra"],
        body="Merge Tier: bogus\n",
    )
    meta_bad = parse_issue_metadata(issue_bad)
    assert meta_bad.uat.tier is None
