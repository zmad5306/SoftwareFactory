"""Extensible frontier provider abstraction, JSON extraction helpers, and provider registry."""

from __future__ import annotations

import json
import re
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from software_factory.models import TokenUsage

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


class FrontierProviderError(RuntimeError):
    """Raised when an external frontier CLI or API provider fails or returns invalid output."""


@dataclass(frozen=True)
class ProviderCapabilities:
    """Declares optional capabilities supported by a frontier provider."""

    supports_session_resume: bool = False
    supports_json_schema: bool = False
    supports_stream_events: bool = False
    supports_native_skills: bool = False
    supports_workspace_tools: bool = True


class FrontierTurnRequest(BaseModel):
    """Inputs for a single structured frontier agent turn."""

    prompt: str
    worktree_path: Path
    model: str = ""
    effort: str = "high"
    json_schema: dict[str, Any] | None = None
    required_keys: tuple[str, ...] = ()
    session_id: str | None = None
    timeout_seconds: int = 600
    read_only: bool = True
    skill_name: str = ""
    skill_path: str = ""
    repo_name: str = ""
    stage: str = ""
    extra_placeholders: dict[str, str] = Field(default_factory=dict)


class FrontierTurnResult(BaseModel):
    """Structured result returned by a frontier provider turn."""

    provider: str
    model: str
    effort: str
    payload: dict[str, Any] = Field(default_factory=dict)
    raw_text: str = ""
    conversation_id: str = ""
    usage: TokenUsage = Field(default_factory=TokenUsage)
    duration_seconds: float = 0.0
    command: list[str] = Field(default_factory=list)
    raw_stdout: str = ""
    raw_stderr: str = ""
    skill_used: str = ""
    events: list[dict[str, Any]] = Field(default_factory=list)


def _find_json_objects(text: str) -> list[str]:
    """Scan free-form text and return top-level balanced `{...}` substrings."""
    objects: list[str] = []
    depth = 0
    start: int | None = None
    in_string = False
    escape = False
    for idx, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                objects.append(text[start : idx + 1])
                start = None
    return objects


def _matches_required(obj: dict[str, Any], required_keys: tuple[str, ...]) -> bool:
    if not required_keys:
        return True
    return all(k in obj for k in required_keys)


def extract_json_object_from_payload(
    payload: Any,
    required_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Unwrap a structured JSON object from common CLI envelope formats."""
    if isinstance(payload, dict):
        if required_keys and _matches_required(payload, required_keys):
            return payload
        for wrapper_key in (
            "structured_output",
            "output",
            "result",
            "data",
            "payload",
            "verdict",
            "plan",
            "response",
            "text",
            "content",
        ):
            inner = payload.get(wrapper_key)
            if isinstance(inner, dict):
                if _matches_required(inner, required_keys):
                    return inner
                try:
                    return extract_json_object_from_payload(inner, required_keys=required_keys)
                except FrontierProviderError:
                    pass
            elif isinstance(inner, str) and inner.strip():
                try:
                    return extract_json_object_from_text(inner, required_keys=required_keys)
                except FrontierProviderError:
                    pass
        if not required_keys:
            return payload
        raise FrontierProviderError(
            f"Frontier JSON payload missing expected keys {list(required_keys)}; "
            f"received keys={sorted(payload.keys())}"
        )
    if isinstance(payload, str):
        return extract_json_object_from_text(payload, required_keys=required_keys)
    raise FrontierProviderError(f"Unsupported frontier payload type: {type(payload).__name__}")


def extract_json_object_from_text(
    text: str,
    required_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Extract a JSON object from raw stdout, markdown fences, or mixed text."""
    stripped = text.strip()
    if not stripped:
        raise FrontierProviderError("Frontier provider returned empty output.")

    # 1. Whole text is JSON
    try:
        loaded = json.loads(stripped)
        if isinstance(loaded, dict):
            return extract_json_object_from_payload(loaded, required_keys=required_keys)
    except (json.JSONDecodeError, FrontierProviderError):
        pass

    # 2. Markdown ```json ... ``` blocks (prefer last block)
    for block in reversed(_FENCED_JSON_RE.findall(stripped)):
        try:
            loaded = json.loads(block.strip())
            if isinstance(loaded, dict):
                return extract_json_object_from_payload(loaded, required_keys=required_keys)
        except (json.JSONDecodeError, FrontierProviderError):
            continue

    # 3. Balanced JSON objects in reverse order (prefer final structured answer)
    for snippet in reversed(_find_json_objects(stripped)):
        try:
            loaded = json.loads(snippet)
            if isinstance(loaded, dict):
                return extract_json_object_from_payload(loaded, required_keys=required_keys)
        except (json.JSONDecodeError, FrontierProviderError):
            continue

    preview = stripped[-500:]
    raise FrontierProviderError(
        f"Could not parse structured JSON from frontier output. Tail:\n{preview}"
    )


class FrontierProvider(ABC):
    """Abstract base class for pluggable frontier CLI/API agents."""

    name: str = "base"
    default_model: str = ""
    default_effort: str = "high"
    capabilities: ProviderCapabilities = ProviderCapabilities()

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        self.options: dict[str, Any] = dict(options or {})

    def normalize_model(self, model: str | None) -> str:
        cleaned = (model or "").strip()
        return cleaned or self.default_model

    def normalize_effort(self, effort: str | None) -> str:
        cleaned = (effort or "").strip().lower()
        return cleaned or self.default_effort

    @abstractmethod
    def is_available(self) -> tuple[bool, str]:
        """Return `(available, detail)` indicating whether this provider can execute."""

    @abstractmethod
    def run_turn(
        self,
        request: FrontierTurnRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> FrontierTurnResult:
        """Execute a frontier turn and return a structured `FrontierTurnResult`."""


FrontierProviderFactory = Callable[[dict[str, Any]], FrontierProvider]


class FrontierProviderRegistry:
    """Extensible registry mapping provider names and aliases to `FrontierProvider` factories."""

    def __init__(self) -> None:
        self._factories: dict[str, FrontierProviderFactory] = {}
        self._aliases: dict[str, str] = {}

    def register(
        self,
        name: str,
        factory: type[FrontierProvider] | FrontierProviderFactory,
        *,
        aliases: tuple[str, ...] = (),
    ) -> None:
        canonical = name.strip().lower()
        if not canonical:
            raise ValueError("Provider name cannot be empty.")
        self._factories[canonical] = factory
        for alias in aliases:
            alias_key = alias.strip().lower()
            if alias_key:
                self._aliases[alias_key] = canonical

    def resolve_name(self, name: str) -> str:
        key = name.strip().lower()
        return self._aliases.get(key, key)

    def create(
        self,
        name: str,
        options: dict[str, Any] | None = None,
    ) -> FrontierProvider:
        canonical = self.resolve_name(name)
        factory = self._factories.get(canonical)
        if factory is None:
            available = ", ".join(self.list_providers())
            raise FrontierProviderError(
                f"Unknown frontier provider '{name}'. Available providers: {available}"
            )
        return factory(dict(options or {}))

    def list_providers(self) -> list[str]:
        return sorted(self._factories.keys())

    def has_provider(self, name: str) -> bool:
        return self.resolve_name(name) in self._factories

    def describe_providers(
        self,
        provider_options: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Return availability, default model/effort, and capability info for all providers."""
        opts_map = provider_options or {}
        descriptions: list[dict[str, Any]] = []
        for name in self.list_providers():
            inst = self.create(name, opts_map.get(name, {}))
            available, detail = inst.is_available()
            descriptions.append(
                {
                    "name": name,
                    "default_model": inst.default_model,
                    "default_effort": inst.default_effort,
                    "available": available,
                    "detail": detail,
                    "capabilities": {
                        "supports_session_resume": inst.capabilities.supports_session_resume,
                        "supports_json_schema": inst.capabilities.supports_json_schema,
                        "supports_stream_events": inst.capabilities.supports_stream_events,
                        "supports_native_skills": inst.capabilities.supports_native_skills,
                        "supports_workspace_tools": inst.capabilities.supports_workspace_tools,
                    },
                }
            )
        return descriptions
