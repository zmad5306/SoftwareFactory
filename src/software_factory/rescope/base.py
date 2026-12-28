"""Extensible issue rescoper provider interface, plan extraction helpers, and registry."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from software_factory.rescope.models import (
    RescopePlan,
    RescopeProviderError,
    RescopeRequest,
    RescopeRunResult,
)
from software_factory.uat.base import _find_json_objects

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


def extract_rescope_plan_from_payload(payload: Any) -> RescopePlan:
    """Validate a `RescopePlan` from a dict or raw text containing JSON."""
    if isinstance(payload, RescopePlan):
        return payload
    if isinstance(payload, dict):
        for wrapper_key in ("structured_output", "plan", "rescope_plan", "result"):
            inner = payload.get(wrapper_key)
            if isinstance(inner, dict) and "decision" in inner:
                return RescopePlan.model_validate(inner)
            if isinstance(inner, str) and inner.strip():
                try:
                    return extract_rescope_plan_from_text(inner)
                except RescopeProviderError:
                    pass
        if "decision" in payload:
            return RescopePlan.model_validate(payload)
        if isinstance(payload.get("response"), str) and payload["response"].strip():
            return extract_rescope_plan_from_text(payload["response"])
        raise RescopeProviderError(
            f"Rescope JSON payload does not contain a valid plan: keys={sorted(payload.keys())}"
        )
    if isinstance(payload, str):
        return extract_rescope_plan_from_text(payload)
    raise RescopeProviderError(f"Unsupported rescope payload type: {type(payload).__name__}")


def extract_rescope_plan_from_text(text: str) -> RescopePlan:
    """Extract and validate a `RescopePlan` from raw stdout or markdown text."""
    stripped = text.strip()
    if not stripped:
        raise RescopeProviderError("Rescope provider returned empty output.")

    try:
        loaded = json.loads(stripped)
        if isinstance(loaded, dict):
            return extract_rescope_plan_from_payload(loaded)
    except (json.JSONDecodeError, ValidationError, RescopeProviderError):
        pass

    for block in reversed(_FENCED_JSON_RE.findall(stripped)):
        try:
            loaded = json.loads(block.strip())
            if isinstance(loaded, dict):
                return extract_rescope_plan_from_payload(loaded)
        except (json.JSONDecodeError, ValidationError, RescopeProviderError):
            continue

    for snippet in reversed(_find_json_objects(stripped)):
        try:
            loaded = json.loads(snippet)
            if isinstance(loaded, dict) and (
                "decision" in loaded or "structured_output" in loaded or "children" in loaded
            ):
                return extract_rescope_plan_from_payload(loaded)
        except (json.JSONDecodeError, ValidationError, RescopeProviderError):
            continue

    preview = stripped[-500:]
    raise RescopeProviderError(
        f"Could not parse RescopePlan JSON from provider output. Tail:\n{preview}"
    )


class RescopeProvider(ABC):
    """Abstract base class for pluggable external issue rescoping CLI/agent drivers."""

    name: str = "base"
    default_model: str = ""
    default_effort: str = "high"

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
        """Check whether the underlying CLI/tool is installed and ready on this machine."""

    @abstractmethod
    def run_rescope(
        self,
        request: RescopeRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> RescopeRunResult:
        """Execute automated issue rescoping and return a structured `RescopeRunResult`."""


RescopeProviderFactory = Callable[[dict[str, Any]], RescopeProvider]


class RescopeProviderRegistry:
    """Extensible registry mapping provider names (and aliases) to `RescopeProvider` factories."""

    def __init__(self) -> None:
        self._factories: dict[str, RescopeProviderFactory] = {}
        self._aliases: dict[str, str] = {}

    def register(
        self,
        name: str,
        factory: type[RescopeProvider] | RescopeProviderFactory,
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
    ) -> RescopeProvider:
        canonical = self.resolve_name(name)
        factory = self._factories.get(canonical)
        if factory is None:
            available = ", ".join(self.list_providers())
            raise RescopeProviderError(
                f"Unknown rescope provider '{name}'. Available providers: {available}"
            )
        return factory(dict(options or {}))

    def list_providers(self) -> list[str]:
        return sorted(self._factories.keys())

    def has_provider(self, name: str) -> bool:
        return self.resolve_name(name) in self._factories
