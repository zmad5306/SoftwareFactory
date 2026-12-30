"""Shared extensible frontier agent provider package (Antigravity, Claude, Codex, Custom CLI, Mock)."""

from __future__ import annotations

from vibefab.frontier.antigravity import AntigravityFrontierProvider
from vibefab.frontier.base import (
    FrontierProvider,
    FrontierProviderError,
    FrontierProviderRegistry,
    FrontierTurnRequest,
    FrontierTurnResult,
    ProviderCapabilities,
    extract_json_object_from_payload,
    extract_json_object_from_text,
)
from vibefab.frontier.claude import (
    CLAUDE_EFFORT_ALIASES,
    CLAUDE_MODEL_ALIASES,
    ClaudeFrontierProvider,
)
from vibefab.frontier.codex import (
    CODEX_EFFORT_ALIASES,
    CODEX_MODEL_ALIASES,
    CodexFrontierProvider,
    normalize_codex_output_schema,
)
from vibefab.frontier.context import (
    DiscoveredAgentFile,
    DiscoveredSkill,
    RepoRefinementContext,
    build_repo_refinement_context,
    compose_refinement_prompt,
    discover_agent_files,
    discover_grill_me_skill,
    discover_refinement_overlay_skill,
    load_bundled_core_skill,
)
from vibefab.frontier.custom_command import (
    CustomCommandFrontierProvider,
    MockFrontierProvider,
)

default_frontier_registry = FrontierProviderRegistry()
default_frontier_registry.register(
    "antigravity",
    AntigravityFrontierProvider,
    aliases=("agy", "gemini-agy", "antigravity-cli"),
)
default_frontier_registry.register(
    "claude",
    ClaudeFrontierProvider,
    aliases=("claude-code", "claude-cli"),
)
default_frontier_registry.register(
    "codex",
    CodexFrontierProvider,
    aliases=("codex-cli", "openai-codex"),
)
default_frontier_registry.register(
    "command",
    CustomCommandFrontierProvider,
    aliases=("custom", "cli", "gemini-cli"),
)
default_frontier_registry.register(
    "mock",
    MockFrontierProvider,
    aliases=("demo", "fake"),
)

__all__ = [
    "CLAUDE_EFFORT_ALIASES",
    "CLAUDE_MODEL_ALIASES",
    "CODEX_EFFORT_ALIASES",
    "CODEX_MODEL_ALIASES",
    "AntigravityFrontierProvider",
    "ClaudeFrontierProvider",
    "CodexFrontierProvider",
    "CustomCommandFrontierProvider",
    "DiscoveredAgentFile",
    "DiscoveredSkill",
    "FrontierProvider",
    "FrontierProviderError",
    "FrontierProviderRegistry",
    "FrontierTurnRequest",
    "FrontierTurnResult",
    "MockFrontierProvider",
    "ProviderCapabilities",
    "RepoRefinementContext",
    "build_repo_refinement_context",
    "compose_refinement_prompt",
    "default_frontier_registry",
    "discover_agent_files",
    "discover_grill_me_skill",
    "discover_refinement_overlay_skill",
    "extract_json_object_from_payload",
    "extract_json_object_from_text",
    "load_bundled_core_skill",
    "normalize_codex_output_schema",
]
