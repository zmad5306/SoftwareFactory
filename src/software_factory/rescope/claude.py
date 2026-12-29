"""Claude Code CLI (`claude -p`) rescope provider implementation."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from typing import Any

from software_factory.config import DEFAULT_CLAUDE_MODEL, DEFAULT_UAT_EFFORT
from software_factory.frontier.claude import (
    build_claude_cli_command,
    claude_envelope_error,
    extract_claude_usage,
    normalize_claude_effort,
    normalize_claude_model,
    sanitize_claude_command,
)
from software_factory.models import TokenUsage
from software_factory.rescope.base import (
    RescopeProvider,
    extract_rescope_plan_from_payload,
    extract_rescope_plan_from_text,
)
from software_factory.rescope.models import (
    RescopeProviderError,
    RescopeRequest,
    RescopeRunResult,
)


class ClaudeRescopeProvider(RescopeProvider):
    """Issue rescoper driver powered by Anthropic Claude Code CLI (`claude -p`)."""

    name: str = "claude"
    default_model: str = DEFAULT_CLAUDE_MODEL
    default_effort: str = DEFAULT_UAT_EFFORT

    @property
    def binary(self) -> str:
        return str(self.options.get("binary") or "claude")

    def normalize_model(self, model: str | None) -> str:
        return normalize_claude_model(model, self.default_model)

    def normalize_effort(self, effort: str | None) -> str:
        return normalize_claude_effort(effort, self.default_effort)

    def is_available(self) -> tuple[bool, str]:
        resolved = shutil.which(self.binary)
        if resolved:
            return True, resolved
        return (
            False,
            f"Claude Code CLI binary '{self.binary}' not found on PATH. "
            "Install `claude` and authenticate (`claude auth login` or ANTHROPIC_API_KEY).",
        )

    def build_command(self, request: RescopeRequest) -> tuple[list[str], str, str]:
        model = self.normalize_model(request.settings.model)
        effort = self.normalize_effort(request.settings.effort)
        cmd = build_claude_cli_command(
            binary=self.binary,
            prompt=request.prompt,
            model=model,
            effort=effort,
            options=self.options,
            output_format="json",
            json_schema=request.json_schema,
        )
        return cmd, model, effort

    def run_rescope(
        self,
        request: RescopeRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> RescopeRunResult:
        available, detail = self.is_available()
        if not available:
            raise RescopeProviderError(detail)

        cmd, model, effort = self.build_command(request)
        skill_name = request.settings.skill.name if request.settings.skill else ""

        if on_event is not None:
            on_event(
                {
                    "type": "rescope_cli_started",
                    "provider": self.name,
                    "model": model,
                    "effort": effort,
                    "skill": skill_name,
                    "binary": self.binary,
                }
            )

        env = os.environ.copy()
        env_overrides = self.options.get("env")
        if isinstance(env_overrides, dict):
            for k, v in env_overrides.items():
                env[str(k)] = str(v)

        timeout_val = (
            int(request.settings.timeout_seconds)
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
            raise RescopeProviderError(
                f"Claude Code CLI executable '{self.binary}' not found: {exc}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise RescopeProviderError(
                f"Claude Code rescope timed out after {request.settings.timeout_seconds}s."
            ) from exc

        duration = round(time.monotonic() - started, 3)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""

        if proc.returncode != 0 and not stdout.strip():
            raise RescopeProviderError(
                f"Claude Code CLI exited with code {proc.returncode}: {stderr.strip()[:600]}"
            )

        usage = TokenUsage()
        plan = None
        envelope: dict[str, Any] | None = None
        try:
            loaded_env = json.loads(stdout.strip())
            if isinstance(loaded_env, dict):
                envelope = loaded_env
        except json.JSONDecodeError:
            envelope = None

        if envelope is not None:
            env_err = claude_envelope_error(envelope)
            if env_err:
                raise RescopeProviderError(
                    f"Claude Code CLI returned error (exit {proc.returncode}): {env_err}"
                )
            usage = extract_claude_usage(envelope)
            try:
                plan = extract_rescope_plan_from_payload(envelope)
            except RescopeProviderError:
                plan = None

        if plan is None:
            plan = extract_rescope_plan_from_text(stdout or stderr)

        return RescopeRunResult(
            provider=self.name,
            model=model,
            effort=effort,
            plan=plan,
            usage=usage,
            duration_seconds=duration,
            command=sanitize_claude_command(cmd),
            raw_stdout=stdout,
            raw_stderr=stderr,
            skill_used=skill_name,
        )
