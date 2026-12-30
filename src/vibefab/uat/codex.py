"""OpenAI Codex CLI (`codex exec`) external UAT / Merge gate provider implementation."""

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

from vibefab.config import DEFAULT_CODEX_MODEL, DEFAULT_UAT_EFFORT
from vibefab.frontier.codex import (
    build_codex_cli_command,
    normalize_codex_effort,
    normalize_codex_model,
    normalize_codex_output_schema,
    parse_codex_jsonl_output,
    read_last_message_file,
)
from vibefab.models import TokenUsage
from vibefab.uat.base import ExternalUATProvider, extract_verdict_from_text
from vibefab.uat.models import (
    ExternalUATRequest,
    ExternalUATRunResult,
    UATProviderError,
)


class CodexCLIProvider(ExternalUATProvider):
    """External UAT / Merge gate driver powered by OpenAI Codex CLI (`codex exec`)."""

    name: str = "codex"
    default_model: str = DEFAULT_CODEX_MODEL
    default_effort: str = DEFAULT_UAT_EFFORT

    @property
    def binary(self) -> str:
        return str(self.options.get("binary") or "codex")

    def normalize_model(self, model: str | None) -> str:
        return normalize_codex_model(model, self.default_model)

    def normalize_effort(self, effort: str | None) -> str:
        return normalize_codex_effort(effort, self.default_effort)

    def is_available(self) -> tuple[bool, str]:
        resolved = shutil.which(self.binary)
        if resolved:
            return True, resolved
        return (
            False,
            f"Codex CLI binary '{self.binary}' not found on PATH. "
            "Install `@openai/codex` and authenticate (`codex login` or OPENAI_API_KEY / CODEX_API_KEY).",
        )

    def build_command(
        self,
        request: ExternalUATRequest,
        *,
        schema_path: Path | None,
        output_last_message_path: Path,
    ) -> tuple[list[str], str, str]:
        """Build the headless `codex exec` CLI command along with normalized `(model, effort)`."""
        model = self.normalize_model(request.settings.model)
        effort = self.normalize_effort(request.settings.effort)
        cmd = build_codex_cli_command(
            binary=self.binary,
            model=model,
            effort=effort,
            options=self.options,
            json_events=True,
            schema_path=schema_path,
            output_last_message_path=output_last_message_path,
            default_sandbox="workspace-write",
        )
        return cmd, model, effort

    def parse_output(
        self,
        stdout: str,
        stderr: str,
        exit_code: int,
        last_message: str = "",
    ) -> tuple[Any, str, TokenUsage, dict[str, Any]]:
        """Parse `codex exec --json` stdout + `-o` last message into `(verdict, thread_id, usage, meta)`."""
        state = parse_codex_jsonl_output(stdout)
        if exit_code != 0 and state.error_message:
            raise UATProviderError(
                f"Codex CLI exited with code {exit_code}: {state.error_message}"
            )
        if exit_code != 0 and not last_message and not state.last_agent_message and not stdout.strip():
            detail = stderr.strip() or f"exit code {exit_code}"
            raise UATProviderError(f"Codex CLI failed (exit {exit_code}): {detail}")

        answer_text = last_message or state.last_agent_message or stdout
        if exit_code != 0 and not answer_text.strip():
            detail = stderr.strip() or state.error_message or f"exit code {exit_code}"
            raise UATProviderError(f"Codex CLI failed (exit {exit_code}): {detail}")

        verdict = extract_verdict_from_text(answer_text)
        meta: dict[str, Any] = {
            "event_count": len(state.events),
        }
        return verdict, state.thread_id, state.usage, meta

    def run_uat(
        self,
        request: ExternalUATRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> ExternalUATRunResult:
        available, reason = self.is_available()
        if not available:
            raise UATProviderError(reason)

        schema_path: Path | None = None
        codex_schema = normalize_codex_output_schema(request.json_schema)
        if codex_schema is not None:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".json",
                prefix="sf_codex_uat_schema_",
                delete=False,
                encoding="utf-8",
            ) as schema_file:
                json.dump(codex_schema, schema_file, indent=2)
                schema_path = Path(schema_file.name)

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".txt",
            prefix="sf_codex_uat_last_",
            delete=False,
            encoding="utf-8",
        ) as last_file:
            last_msg_path = Path(last_file.name)

        try:
            cmd, resolved_model, resolved_effort = self.build_command(
                request,
                schema_path=schema_path,
                output_last_message_path=last_msg_path,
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
                    input=request.prompt,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=timeout_val,
                    env=env,
                )
            except FileNotFoundError as exc:
                raise UATProviderError(
                    f"Codex CLI binary '{self.binary}' could not be executed: {exc}"
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise UATProviderError(
                    f"Codex CLI timed out after {request.settings.timeout_seconds}s."
                ) from exc

            duration = round(time.monotonic() - started, 3)
            last_msg = read_last_message_file(last_msg_path)
            verdict, thread_id, usage, meta = self.parse_output(
                proc.stdout,
                proc.stderr,
                proc.returncode,
                last_message=last_msg,
            )

            return ExternalUATRunResult(
                verdict=verdict,
                provider=self.name,
                model=resolved_model,
                effort=resolved_effort,
                skill_name=request.settings.skill.name if request.settings.skill else "",
                skill_path=request.settings.skill.path if request.settings.skill else None,
                command=cmd,
                exit_code=proc.returncode,
                duration_seconds=duration,
                conversation_id=thread_id,
                raw_stdout=proc.stdout,
                raw_stderr=proc.stderr,
                usage=usage,
                metadata=meta,
            )
        finally:
            if schema_path is not None:
                with contextlib.suppress(OSError):
                    schema_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                last_msg_path.unlink(missing_ok=True)
