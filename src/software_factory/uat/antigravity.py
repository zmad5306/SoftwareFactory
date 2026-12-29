"""Antigravity CLI (`agy`) external UAT provider implementation."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from software_factory.config import DEFAULT_UAT_EFFORT, DEFAULT_UAT_MODEL
from software_factory.models import TokenUsage
from software_factory.uat.base import (
    ExternalUATProvider,
    extract_verdict_from_payload,
    extract_verdict_from_text,
)
from software_factory.uat.models import (
    ExternalUATRequest,
    ExternalUATRunResult,
    UATProviderError,
)

# Friendly short-name aliases mapped to canonical Antigravity CLI model slugs.
ANTIGRAVITY_MODEL_ALIASES: dict[str, str] = {
    "neon": "gemini-4-neon",
    "gemini-neon": "gemini-4-neon",
    "gemini 4 neon": "gemini-4-neon",
    "gemini4-neon": "gemini-4-neon",
    "antigravity-neon": "gemini-4-neon",
    "helium": "gemini-helium",
    "gemini-helium": "gemini-helium",
    "gemini 4 helium": "gemini-helium",
    "carbon": "gemini-4-carbon",
    "gemini-carbon": "gemini-4-carbon",
    "gemini 4 carbon": "gemini-4-carbon",
    "hydrogen": "gemini-4-hydrogen",
    "gemini-hydrogen": "gemini-4-hydrogen",
    "gemini 4 hydrogen": "gemini-4-hydrogen",
    "argon": "gemini-4-argon",
    "gemini-argon": "gemini-4-argon",
    "gemini 4 argon": "gemini-4-argon",
    "orchestrator": "gemini-pro-orchestrator",
    "gemini-orchestrator": "gemini-pro-orchestrator",
}

ANTIGRAVITY_EFFORT_ALIASES: dict[str, str] = {
    "low": "low",
    "medium": "medium",
    "med": "medium",
    "high": "high",
    "extra": "xhigh",
    "extra-high": "xhigh",
    "extra_high": "xhigh",
    "extra high": "xhigh",
    "xhigh": "xhigh",
    "max": "max",
}

_EFFORT_SUFFIXES = ("-low", "-medium", "-high", "-xhigh", "-max")


def _extract_usage(envelope: dict[str, Any]) -> TokenUsage:
    raw = envelope.get("usage")
    if not isinstance(raw, dict):
        result_obj = envelope.get("result")
        if isinstance(result_obj, dict) and isinstance(result_obj.get("usage"), dict):
            raw = result_obj["usage"]
        else:
            return TokenUsage()

    has_prompt_tokens = raw.get("prompt_tokens") is not None
    raw_prompt = max(0, int(raw.get("prompt_tokens") or 0))
    raw_input = max(0, int(raw.get("input_tokens") or raw.get("total_input_tokens") or 0))
    cached_tokens = max(
        0,
        int(
            raw.get("cached_tokens")
            or raw.get("cache_read_tokens")
            or raw.get("cached_input_tokens")
            or 0
        ),
    )
    cache_creation_tokens = max(
        0,
        int(
            raw.get("cache_creation_tokens")
            or raw.get("cache_creation_input_tokens")
            or 0
        ),
    )
    completion_tokens = max(
        0,
        int(
            raw.get("completion_tokens")
            or raw.get("output_tokens")
            or raw.get("total_output_tokens")
            or 0
        ),
    )
    reported_total = max(0, int(raw.get("total_tokens") or 0))

    if has_prompt_tokens:
        prompt_tokens = raw_prompt
        if prompt_tokens < cached_tokens:
            prompt_tokens = raw_prompt + cached_tokens + cache_creation_tokens
    else:
        prompt_tokens = raw_input
        if cached_tokens > 0 or cache_creation_tokens > 0:
            additive_prompt = raw_input + cached_tokens + cache_creation_tokens
            if reported_total > 0:
                additive_total = additive_prompt + completion_tokens
                inclusive_total = raw_input + completion_tokens
                if raw_input < cached_tokens or abs(additive_total - reported_total) < abs(
                    inclusive_total - reported_total
                ):
                    prompt_tokens = additive_prompt
            elif raw_input < cached_tokens:
                prompt_tokens = additive_prompt

    if prompt_tokens < cached_tokens:
        prompt_tokens = prompt_tokens + cached_tokens

    cost = max(0.0, float(raw.get("estimated_cost_usd") or raw.get("cost_usd") or 0.0))
    return TokenUsage(
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        completion_tokens=completion_tokens,
        estimated_cost_usd=cost,
    )


class AntigravityCLIProvider(ExternalUATProvider):
    """External UAT driver powered by Google Antigravity CLI (`agy -p ...`)."""

    name: str = "antigravity"
    default_model: str = DEFAULT_UAT_MODEL
    default_effort: str = DEFAULT_UAT_EFFORT

    @property
    def binary(self) -> str:
        return str(self.options.get("binary") or "agy")

    def normalize_model(self, model: str | None) -> str:
        cleaned = (model or "").strip()
        if not cleaned:
            return self.default_model
        lowered = cleaned.lower()
        return ANTIGRAVITY_MODEL_ALIASES.get(lowered, cleaned)

    def normalize_effort(self, effort: str | None) -> str:
        cleaned = (effort or "").strip().lower()
        if not cleaned:
            return self.default_effort
        if cleaned in ANTIGRAVITY_EFFORT_ALIASES:
            return ANTIGRAVITY_EFFORT_ALIASES[cleaned]
        valid = ", ".join(sorted(set(ANTIGRAVITY_EFFORT_ALIASES.values())))
        raise ValueError(
            f"Unsupported Antigravity effort '{effort}'. Valid levels: {valid}"
        )

    def is_available(self) -> tuple[bool, str]:
        resolved = shutil.which(self.binary)
        if resolved:
            return True, resolved
        return (
            False,
            f"Antigravity CLI binary '{self.binary}' not found on PATH. "
            "Install `agy` and authenticate (`agy`) on the host machine.",
        )

    def build_command(
        self,
        request: ExternalUATRequest,
        *,
        schema_path: Path,
    ) -> tuple[list[str], str, str]:
        """Build the exact headless `agy` CLI command along with normalized (model, effort)."""
        model = self.normalize_model(request.settings.model)
        effort = self.normalize_effort(request.settings.effort)

        cmd: list[str] = [
            self.binary,
            "-p",
            request.prompt,
            "--output-format",
            "json",
            "--json-schema",
            str(schema_path),
        ]

        if model:
            cmd.extend(["--model", model])

        # Per Antigravity CLI docs, `--effort` is not adjustable for Orchestrator slugs
        # and is redundant if the model slug already embeds an effort suffix.
        model_lower = model.lower()
        has_embedded_effort = any(model_lower.endswith(sfx) for sfx in _EFFORT_SUFFIXES)
        if effort and "orchestrator" not in model_lower and not has_embedded_effort:
            cmd.extend(["--effort", effort])

        mode = self.options.get("mode", "auto")
        if mode is not None and str(mode).strip():
            cmd.extend(["--mode", str(mode).strip()])

        if bool(self.options.get("sandbox", False)):
            cmd.append("--sandbox")

        if bool(self.options.get("dangerously_skip_permissions", False)):
            cmd.append("--dangerously-skip-permissions")

        agent = self.options.get("agent")
        if agent is not None and str(agent).strip():
            cmd.extend(["--agent", str(agent).strip()])

        timeout_seconds = int(request.settings.timeout_seconds or 0)
        if timeout_seconds > 0:
            cmd.extend(["--print-timeout", f"{timeout_seconds}s"])

        extra_args = self.options.get("extra_args") or []
        if isinstance(extra_args, list):
            cmd.extend(str(arg) for arg in extra_args)

        return cmd, model, effort

    def parse_stdout(
        self,
        stdout: str,
        stderr: str,
        exit_code: int,
    ) -> tuple[Any, str, TokenUsage, dict[str, Any]]:
        """Parse `agy --output-format json` stdout into (verdict, conversation_id, usage, meta)."""
        stripped = stdout.strip()
        envelope: dict[str, Any] | None = None
        if stripped:
            try:
                loaded = json.loads(stripped)
                if isinstance(loaded, dict):
                    envelope = loaded
            except json.JSONDecodeError:
                envelope = None

        if envelope is not None:
            status = str(envelope.get("status") or "").strip().upper()
            error_msg = str(envelope.get("error") or "").strip()
            if exit_code != 0 or error_msg or status in {"ERROR", "FAILED", "CANCELLED", "TIMEOUT"}:
                detail = error_msg or stderr.strip() or f"status={status or 'unknown'}"
                raise UATProviderError(
                    f"Antigravity CLI exited with code {exit_code}: {detail}"
                )
            verdict = extract_verdict_from_payload(envelope)
            conv_id = str(envelope.get("conversation_id") or "")
            usage = _extract_usage(envelope)
            meta = {
                "status": envelope.get("status", ""),
                "num_turns": envelope.get("num_turns"),
                "cli_duration_seconds": envelope.get("duration_seconds"),
            }
            return verdict, conv_id, usage, meta

        if exit_code != 0:
            detail = stderr.strip() or stripped[-400:] or f"exit code {exit_code}"
            raise UATProviderError(f"Antigravity CLI failed (exit {exit_code}): {detail}")

        verdict = extract_verdict_from_text(stdout)
        return verdict, "", TokenUsage(), {}

    def run_uat(
        self,
        request: ExternalUATRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> ExternalUATRunResult:
        available, reason = self.is_available()
        if not available:
            raise UATProviderError(reason)

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            prefix="sf_uat_schema_",
            delete=False,
            encoding="utf-8",
        ) as schema_file:
            json.dump(request.json_schema, schema_file, indent=2)
            schema_path = Path(schema_file.name)

        try:
            cmd, resolved_model, resolved_effort = self.build_command(
                request,
                schema_path=schema_path,
            )

            if on_event is not None:
                on_event(
                    {
                        "type": "uat_cli_started",
                        "provider": self.name,
                        "model": resolved_model,
                        "effort": resolved_effort,
                        "skill": request.settings.skill.name if request.settings.skill else "",
                        "binary": self.binary,
                    }
                )

            env = os.environ.copy()
            env_overrides = self.options.get("env")
            if isinstance(env_overrides, dict):
                for k, v in env_overrides.items():
                    env[str(k)] = str(v)

            timeout_val = (
                int(request.settings.timeout_seconds) + 30
                if request.settings.timeout_seconds > 0
                else None
            )
            started = time.monotonic()
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(request.worktree_path),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=timeout_val,
                    env=env,
                )
            except FileNotFoundError as exc:
                raise UATProviderError(
                    f"Antigravity CLI binary '{self.binary}' could not be executed: {exc}"
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise UATProviderError(
                    f"Antigravity CLI timed out after {request.settings.timeout_seconds}s."
                ) from exc

            duration = round(time.monotonic() - started, 3)
            verdict, conversation_id, usage, meta = self.parse_stdout(
                proc.stdout,
                proc.stderr,
                proc.returncode,
            )

            return ExternalUATRunResult(
                verdict=verdict,
                provider=self.name,
                model=resolved_model,
                effort=resolved_effort,
                skill_name=request.settings.skill.name if request.settings.skill else "",
                skill_path=request.settings.skill.path if request.settings.skill else None,
                command=[cmd[0], *[c if len(c) <= 120 else f"{c[:117]}..." for c in cmd[1:]]],
                exit_code=proc.returncode,
                duration_seconds=duration,
                conversation_id=conversation_id,
                raw_stdout=proc.stdout,
                raw_stderr=proc.stderr,
                usage=usage,
                metadata=meta,
            )
        finally:
            with contextlib.suppress(OSError):
                schema_path.unlink(missing_ok=True)
