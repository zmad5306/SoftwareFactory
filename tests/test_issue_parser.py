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
