"""Claude Code CLI (`claude -p`) external UAT / Merge gate provider implementation."""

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


class ClaudeCLIProvider(ExternalUATProvider):
    """External UAT / Merge gate driver powered by Anthropic Claude Code CLI (`claude -p`)."""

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

    def build_command(self, request: ExternalUATRequest) -> tuple[list[str], str, str]:
        """Build the headless `claude -p` CLI command along with normalized `(model, effort)`."""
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

    def parse_stdout(
        self,
        stdout: str,
        stderr: str,
        exit_code: int,
    ) -> tuple[Any, str, TokenUsage, dict[str, Any]]:
        """Parse `claude -p --output-format json` stdout into `(verdict, session_id, usage, meta)`."""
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
            env_err = claude_envelope_error(envelope)
            if exit_code != 0 or env_err:
                detail = env_err or stderr.strip() or f"exit code {exit_code}"
                raise UATProviderError(
                    f"Claude Code CLI exited with code {exit_code}: {detail}"
                )
            verdict = extract_verdict_from_payload(envelope)
            session_id = str(
                envelope.get("session_id") or envelope.get("conversation_id") or ""
            )
            usage = extract_claude_usage(envelope)
            meta = {
                "subtype": envelope.get("subtype", ""),
                "num_turns": envelope.get("num_turns"),
                "duration_ms": envelope.get("duration_ms"),
                "total_cost_usd": envelope.get("total_cost_usd"),
            }
            return verdict, session_id, usage, meta

        if exit_code != 0:
            detail = stderr.strip() or stripped[-400:] or f"exit code {exit_code}"
            raise UATProviderError(f"Claude Code CLI failed (exit {exit_code}): {detail}")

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

        cmd, resolved_model, resolved_effort = self.build_command(request)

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
                f"Claude Code CLI binary '{self.binary}' could not be executed: {exc}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise UATProviderError(
                f"Claude Code CLI timed out after {request.settings.timeout_seconds}s."
            ) from exc

        duration = round(time.monotonic() - started, 3)
        verdict, session_id, usage, meta = self.parse_stdout(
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
            command=sanitize_claude_command(cmd),
            exit_code=proc.returncode,
            duration_seconds=duration,
            conversation_id=session_id,
            raw_stdout=proc.stdout,
            raw_stderr=proc.stderr,
            usage=usage,
            metadata=meta,
        )
