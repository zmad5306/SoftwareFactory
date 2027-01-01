"""Extensible automated issue rescoping framework (Antigravity, Claude, Codex, custom CLI)."""

from __future__ import annotations

from vibefab.rescope.antigravity import AntigravityRescopeProvider
from vibefab.rescope.base import (
    RescopeProvider,
    RescopeProviderRegistry,
    extract_rescope_plan_from_payload,
    extract_rescope_plan_from_text,
)
from vibefab.rescope.claude import ClaudeRescopeProvider
from vibefab.rescope.codex import CodexRescopeProvider
from vibefab.rescope.custom_command import (
    CustomCommandRescopeProvider,
    MockRescopeProvider,
)
from vibefab.rescope.executor import (
    build_parent_acceptance_prompt,
    build_parent_story_context,
    build_rescope_prompt,
    discover_issue_planner_skill,
    execute_rescope,
    extract_tracked_sub_issues,
    is_parent_acceptance_followup,
    maybe_complete_tracking_parent,
    parse_split_from,
    render_child_issue_body,
    render_rescope_comment,
    resolve_rescope_settings,
    rewrite_issue_depends_on,
)
from vibefab.rescope.models import (
    PARENT_ACCEPT_COMMENT_MARKER,
    RESCOPE_COMMENT_MARKER,
    ParentAcceptanceGap,
    ParentAcceptanceOutcome,
    ParentAcceptanceVerdict,
    RescopedChildIssue,
    RescopeExecutionOutcome,
    RescopePlan,
    RescopeProviderError,
    RescopeRequest,
    RescopeRunResult,
    ResolvedRescopeSettings,
    ResolvedRescopeSkill,
)


def create_default_rescope_registry() -> RescopeProviderRegistry:
    """Create the built-in rescope provider registry (Antigravity, Claude, Codex, command, mock)."""
    registry = RescopeProviderRegistry()
    registry.register(
        "antigravity",
        AntigravityRescopeProvider,
        aliases=("agy", "gemini-antigravity"),
    )
    registry.register(
        "claude",
        ClaudeRescopeProvider,
        aliases=("claude-code", "claude-cli"),
    )
    registry.register(
        "codex",
        CodexRescopeProvider,
        aliases=("codex-cli", "openai-codex"),
    )
    registry.register(
        "command",
        CustomCommandRescopeProvider,
        aliases=("cli", "custom"),
    )
    registry.register(
        "mock",
        MockRescopeProvider,
        aliases=("dry-run",),
    )
    return registry


__all__ = [
    "PARENT_ACCEPT_COMMENT_MARKER",
    "RESCOPE_COMMENT_MARKER",
    "AntigravityRescopeProvider",
    "ClaudeRescopeProvider",
    "CodexRescopeProvider",
    "CustomCommandRescopeProvider",
    "MockRescopeProvider",
    "ParentAcceptanceGap",
    "ParentAcceptanceOutcome",
    "ParentAcceptanceVerdict",
    "RescopeExecutionOutcome",
    "RescopePlan",
    "RescopeProvider",
    "RescopeProviderError",
    "RescopeProviderRegistry",
    "RescopeRequest",
    "RescopeRunResult",
    "RescopedChildIssue",
    "ResolvedRescopeSettings",
    "ResolvedRescopeSkill",
    "build_parent_acceptance_prompt",
    "build_parent_story_context",
    "build_rescope_prompt",
    "create_default_rescope_registry",
    "discover_issue_planner_skill",
    "execute_rescope",
    "extract_rescope_plan_from_payload",
    "extract_rescope_plan_from_text",
    "extract_tracked_sub_issues",
    "is_parent_acceptance_followup",
    "maybe_complete_tracking_parent",
    "parse_split_from",
    "render_child_issue_body",
    "render_rescope_comment",
    "resolve_rescope_settings",
    "rewrite_issue_depends_on",
]
