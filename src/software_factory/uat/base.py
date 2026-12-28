"""Extensible external UAT provider interface, verdict extraction helpers, and registry."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from software_factory.uat.models import (
    ExternalUATRequest,
    ExternalUATRunResult,
    ExternalUATVerdict,
    UATProviderError,
)

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


def _find_json_objects(text: str) -> list[str]:
    """Extract balanced JSON object substrings from free-form text."""
    candidates: list[str] = []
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
        elif ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                candidates.append(text[start : idx + 1])
                start = None

    return candidates


def extract_verdict_from_payload(payload: Any) -> ExternalUATVerdict:
    """Validate an `ExternalUATVerdict` from a dict or raw text containing JSON."""
    if isinstance(payload, ExternalUATVerdict):
        return payload
    if isinstance(payload, dict):
        # Unwrap common CLI envelopes (`structured_output`, `verdict`, `result`).
        for wrapper_key in ("structured_output", "verdict", "result"):
            inner = payload.get(wrapper_key)
            if isinstance(inner, dict) and "decision" in inner:
                return ExternalUATVerdict.model_validate(inner)
            if isinstance(inner, str) and inner.strip():
                try:
                    return extract_verdict_from_text(inner)
                except UATProviderError:
                    pass
        if "decision" in payload:
            return ExternalUATVerdict.model_validate(payload)
        if isinstance(payload.get("response"), str) and payload["response"].strip():
            return extract_verdict_from_text(payload["response"])
        raise UATProviderError(
            f"External UAT JSON payload does not contain a valid verdict: keys={sorted(payload.keys())}"
        )
    if isinstance(payload, str):
        return extract_verdict_from_text(payload)
    raise UATProviderError(f"Unsupported UAT payload type: {type(payload).__name__}")


def extract_verdict_from_text(text: str) -> ExternalUATVerdict:
    """Extract and validate an `ExternalUATVerdict` from raw stdout or markdown text."""
    stripped = text.strip()
    if not stripped:
        raise UATProviderError("External UAT provider returned empty output.")

    # 1. Direct JSON parse
    try:
        loaded = json.loads(stripped)
        if isinstance(loaded, dict):
            return extract_verdict_from_payload(loaded)
    except (json.JSONDecodeError, ValidationError, UATProviderError):
        pass

    # 2. Fenced ```json ... ``` blocks (try last first since final answer is typically at the end)
    for block in reversed(_FENCED_JSON_RE.findall(stripped)):
        try:
            loaded = json.loads(block.strip())
            if isinstance(loaded, dict):
                return extract_verdict_from_payload(loaded)
        except (json.JSONDecodeError, ValidationError, UATProviderError):
            continue

    # 3. Balanced JSON object scan (last object first)
    for snippet in reversed(_find_json_objects(stripped)):
        try:
            loaded = json.loads(snippet)
            if isinstance(loaded, dict) and (
                "decision" in loaded or "structured_output" in loaded
            ):
                return extract_verdict_from_payload(loaded)
        except (json.JSONDecodeError, ValidationError, UATProviderError):
            continue

    preview = stripped[-500:]
    raise UATProviderError(
        f"Could not parse ExternalUATVerdict JSON from provider output. Tail:\n{preview}"
    )


class ExternalUATProvider(ABC):
    """Abstract base class for pluggable external UAT CLI/agent drivers."""

    name: str = "base"
    default_model: str = ""
    default_effort: str = "high"

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        self.options: dict[str, Any] = dict(options or {})

    def normalize_model(self, model: str | None) -> str:
        """Resolve provider-specific model aliases or return the provider default."""
        cleaned = (model or "").strip()
        return cleaned or self.default_model

    def normalize_effort(self, effort: str | None) -> str:
        """Resolve provider-specific effort aliases or return the provider default."""
        cleaned = (effort or "").strip().lower()
        return cleaned or self.default_effort

    @abstractmethod
    def is_available(self) -> tuple[bool, str]:
        """Check whether the underlying CLI/tool is installed and ready on this machine."""

    @abstractmethod
    def run_uat(
        self,
        request: ExternalUATRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> ExternalUATRunResult:
        """Execute external UAT in `request.worktree_path` and return a structured result."""


ProviderFactory = Callable[[dict[str, Any]], ExternalUATProvider]


class UATProviderRegistry:
    """Extensible registry mapping provider names (and aliases) to `ExternalUATProvider` factories."""

    def __init__(self) -> None:
        self._factories: dict[str, ProviderFactory] = {}
        self._aliases: dict[str, str] = {}

    def register(
        self,
        name: str,
        factory: type[ExternalUATProvider] | ProviderFactory,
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
    ) -> ExternalUATProvider:
        canonical = self.resolve_name(name)
        factory = self._factories.get(canonical)
        if factory is None:
            available = ", ".join(self.list_providers())
            raise UATProviderError(
                f"Unknown external UAT provider '{name}'. Available providers: {available}"
            )
        return factory(dict(options or {}))

    def list_providers(self) -> list[str]:
        return sorted(self._factories.keys())

    def has_provider(self, name: str) -> bool:
        return self.resolve_name(name) in self._factories
