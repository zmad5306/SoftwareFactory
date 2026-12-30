"""OpenAI Codex CLI (`codex exec`) rescope provider implementation."""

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
from vibefab.rescope.base import (
    RescopeProvider,
    extract_rescope_plan_from_text,
)
from vibefab.rescope.models import (
    RescopeProviderError,
    RescopeRequest,
    RescopeRunResult,
)


class CodexRescopeProvider(RescopeProvider):
    """Issue rescoper driver powered by OpenAI Codex CLI (`codex exec`)."""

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
        request: RescopeRequest,
        *,
        schema_path: Path | None,
        output_last_message_path: Path,
    ) -> tuple[list[str], str, str]:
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
            default_sandbox="read-only",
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

        schema_path: Path | None = None
        codex_schema = normalize_codex_output_schema(request.json_schema)
        if codex_schema is not None:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".json",
                prefix="sf_codex_rescope_schema_",
                delete=False,
                encoding="utf-8",
            ) as sf:
                json.dump(codex_schema, sf, indent=2)
                schema_path = Path(sf.name)

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".txt",
            prefix="sf_codex_rescope_last_",
            delete=False,
            encoding="utf-8",
        ) as lf:
            last_msg_path = Path(lf.name)

        try:
            cmd, model, effort = self.build_command(
                request,
                schema_path=schema_path,
                output_last_message_path=last_msg_path,
            )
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
                    input=request.prompt,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=timeout_val,
                    env=env,
                )
            except FileNotFoundError as exc:
                raise RescopeProviderError(
                    f"Codex CLI executable '{self.binary}' not found: {exc}"
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise RescopeProviderError(
                    f"Codex rescope timed out after {request.settings.timeout_seconds}s."
                ) from exc

            duration = round(time.monotonic() - started, 3)
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            state = parse_codex_jsonl_output(stdout)
            last_msg = read_last_message_file(last_msg_path)

            if proc.returncode != 0 and state.error_message:
                raise RescopeProviderError(
                    f"Codex CLI exited with code {proc.returncode}: {state.error_message}"
                )
            if proc.returncode != 0 and not last_msg and not state.last_agent_message and not stdout.strip():
                raise RescopeProviderError(
                    f"Codex CLI exited with code {proc.returncode}: {stderr.strip()[:600]}"
                )

            answer_text = last_msg or state.last_agent_message or stdout or stderr
            plan = extract_rescope_plan_from_text(answer_text)

            return RescopeRunResult(
                provider=self.name,
                model=model,
                effort=effort,
                plan=plan,
                usage=state.usage,
                duration_seconds=duration,
                command=cmd,
                raw_stdout=stdout,
                raw_stderr=stderr,
                skill_used=skill_name,
            )
        finally:
            if schema_path is not None:
                with contextlib.suppress(OSError):
                    schema_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                last_msg_path.unlink(missing_ok=True)
