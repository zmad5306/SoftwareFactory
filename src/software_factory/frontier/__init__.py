"""Shared extensible frontier agent provider package (Antigravity, Custom CLI, Mock)."""

from __future__ import annotations

from software_factory.frontier.antigravity import AntigravityFrontierProvider
from software_factory.frontier.base import (
    FrontierProvider,
    FrontierProviderError,
    FrontierProviderRegistry,
    FrontierTurnRequest,
    FrontierTurnResult,
    ProviderCapabilities,
    extract_json_object_from_payload,
    extract_json_object_from_text,
)
from software_factory.frontier.context import (
    DiscoveredAgentFile,
    DiscoveredSkill,
    RepoGroomingContext,
    build_repo_grooming_context,
    compose_grooming_prompt,
    discover_agent_files,
    discover_grooming_overlay_skill,
    load_bundled_core_skill,
)
from software_factory.frontier.custom_command import (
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
    "command",
    CustomCommandFrontierProvider,
    aliases=("custom", "cli", "claude", "codex", "gemini-cli"),
)
default_frontier_registry.register(
    "mock",
    MockFrontierProvider,
    aliases=("demo", "fake"),
)

__all__ = [
    "AntigravityFrontierProvider",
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
    "RepoGroomingContext",
    "build_repo_grooming_context",
    "compose_grooming_prompt",
    "default_frontier_registry",
    "discover_agent_files",
    "discover_grooming_overlay_skill",
    "extract_json_object_from_payload",
    "extract_json_object_from_text",
    "load_bundled_core_skill",
]
