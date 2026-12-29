"""Extensible automated issue rescoping framework (Antigravity, Claude, Codex, custom CLI)."""

from __future__ import annotations

from software_factory.rescope.antigravity import AntigravityRescopeProvider
from software_factory.rescope.base import (
    RescopeProvider,
    RescopeProviderRegistry,
    extract_rescope_plan_from_payload,
    extract_rescope_plan_from_text,
)
from software_factory.rescope.claude import ClaudeRescopeProvider
from software_factory.rescope.codex import CodexRescopeProvider
from software_factory.rescope.custom_command import (
    CustomCommandRescopeProvider,
    MockRescopeProvider,
)
from software_factory.rescope.executor import (
    build_rescope_prompt,
    discover_issue_planner_skill,
    execute_rescope,
    render_child_issue_body,
    render_rescope_comment,
    resolve_rescope_settings,
    rewrite_issue_depends_on,
)
from software_factory.rescope.models import (
    RESCOPE_COMMENT_MARKER,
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
    "RESCOPE_COMMENT_MARKER",
    "AntigravityRescopeProvider",
    "ClaudeRescopeProvider",
    "CodexRescopeProvider",
    "CustomCommandRescopeProvider",
    "MockRescopeProvider",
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
    "build_rescope_prompt",
    "create_default_rescope_registry",
    "discover_issue_planner_skill",
    "execute_rescope",
    "extract_rescope_plan_from_payload",
    "extract_rescope_plan_from_text",
    "render_child_issue_body",
    "render_rescope_comment",
    "resolve_rescope_settings",
    "rewrite_issue_depends_on",
]
