"""Generic custom-command CLI frontier provider and deterministic mock provider."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from software_factory.frontier.base import (
    FrontierProvider,
    FrontierProviderError,
    FrontierTurnRequest,
    FrontierTurnResult,
    ProviderCapabilities,
    extract_json_object_from_text,
)
from software_factory.models import TokenUsage


class CustomCommandFrontierProvider(FrontierProvider):
    """Config-driven frontier provider for integrating Claude Code, Codex, Gemini CLI, etc.

    Example in `factory.yml`:
        grooming:
          provider: "command"
          providers:
            command:
              command: ["claude", "-p", "{prompt}", "--model", "{model}", "--output-format", "json"]
              resume_command: ["claude", "--resume", "{session_id}", "-p", "{prompt}", "--output-format", "json"]
    """

    name: str = "command"
    default_model: str = "default"
    default_effort: str = "high"
    capabilities: ProviderCapabilities = ProviderCapabilities(
        supports_session_resume=False,
        supports_json_schema=False,
        supports_stream_events=False,
        supports_native_skills=False,
        supports_workspace_tools=True,
    )

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        super().__init__(options)
        has_resume = isinstance(self.options.get("resume_command"), list) and bool(
            self.options.get("resume_command")
        )
        cmd_list = self.options.get("command") or []
        has_schema = isinstance(cmd_list, list) and any(
            "{schema_file}" in str(part) for part in cmd_list
        )
        self.capabilities = ProviderCapabilities(
            supports_session_resume=has_resume,
            supports_json_schema=has_schema,
            supports_stream_events=False,
            supports_native_skills=False,
            supports_workspace_tools=True,
        )

    def _template_for_request(self, request: FrontierTurnRequest) -> list[str]:
        if request.session_id and isinstance(self.options.get("resume_command"), list):
            resume_raw = self.options["resume_command"]
            if resume_raw:
                return [str(p) for p in resume_raw]
        raw = self.options.get("command")
        if isinstance(raw, list) and raw:
            return [str(p) for p in raw]
        raise FrontierProviderError(
            "Custom command frontier provider requires a non-empty `command` list in provider options."
        )

    def is_available(self) -> tuple[bool, str]:
        raw = self.options.get("command")
        if not isinstance(raw, list) or not raw:
            return False, "No `command` list configured under `providers.command`."
        executable = str(raw[0])
        if Path(executable).is_file() or shutil.which(executable):
            return True, executable
        return False, f"Custom command executable '{executable}' not found on PATH."

    def run_turn(
        self,
        request: FrontierTurnRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> FrontierTurnResult:
        template = self._template_for_request(request)
        model = self.normalize_model(request.model)
        effort = self.normalize_effort(request.effort)

        with (
            tempfile.NamedTemporaryFile(
                mode="w", suffix=".txt", prefix="sf_frontier_prompt_", delete=False, encoding="utf-8"
            ) as pf,
            tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", prefix="sf_frontier_schema_", delete=False, encoding="utf-8"
            ) as sf,
        ):
            pf.write(request.prompt)
            prompt_path = Path(pf.name)
            json.dump(request.json_schema or {}, sf, indent=2)
            schema_path = Path(sf.name)

        try:
            replacements: dict[str, str] = {
                "prompt": request.prompt,
                "prompt_file": str(prompt_path),
                "schema_file": str(schema_path),
                "session_id": request.session_id or "",
                "model": model,
                "effort": effort,
                "skill_name": request.skill_name,
                "skill_path": request.skill_path,
                "worktree": str(request.worktree_path),
                "repo": request.repo_name,
                "stage": request.stage,
                **request.extra_placeholders,
            }

            def _sub(part: str) -> str:
                out = part
                for k, v in replacements.items():
                    out = out.replace(f"{{{k}}}", v)
                return out

            cmd = [_sub(part) for part in template]

            if on_event is not None:
                on_event(
                    {
                        "type": "frontier_cli_started",
                        "stage": request.stage,
                        "provider": self.name,
                        "model": model,
                        "effort": effort,
                        "skill": request.skill_name,
                        "binary": cmd[0],
                    }
                )

            env = os.environ.copy()
            env_overrides = self.options.get("env")
            if isinstance(env_overrides, dict):
                for k, v in env_overrides.items():
                    env[str(k)] = str(v)

            timeout_val = int(request.timeout_seconds) if request.timeout_seconds > 0 else None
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
                raise FrontierProviderError(
                    f"Custom frontier executable '{cmd[0]}' not found: {exc}"
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise FrontierProviderError(
                    f"Custom frontier command timed out after {request.timeout_seconds}s."
                ) from exc

            if cancel_event is not None and cancel_event.is_set():
                raise FrontierProviderError("Frontier grooming stage canceled by user.")

            duration = round(time.monotonic() - started, 3)
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            if proc.returncode != 0 and not stdout.strip():
                raise FrontierProviderError(
                    f"Custom frontier command exited with code {proc.returncode}: {stderr.strip()[:600]}"
                )

            payload = extract_json_object_from_text(
                stdout or stderr,
                required_keys=request.required_keys,
            )
            conv_id = str(
                payload.get("conversation_id")
                or payload.get("session_id")
                or request.session_id
                or ""
            ).strip()
            return FrontierTurnResult(
                provider=self.name,
                model=model,
                effort=effort,
                payload=payload,
                raw_text=stdout,
                conversation_id=conv_id,
                usage=TokenUsage(),
                duration_seconds=duration,
                command=cmd,
                raw_stdout=stdout,
                raw_stderr=stderr,
                skill_used=request.skill_name,
            )
        finally:
            with contextlib.suppress(OSError):
                prompt_path.unlink(missing_ok=True)
                schema_path.unlink(missing_ok=True)


class MockFrontierProvider(FrontierProvider):
    """Deterministic in-process frontier provider for tests and interactive `--demo` mode."""

    name: str = "mock"
    default_model: str = "mock-frontier"
    default_effort: str = "high"
    capabilities: ProviderCapabilities = ProviderCapabilities(
        supports_session_resume=True,
        supports_json_schema=True,
        supports_stream_events=True,
        supports_native_skills=True,
        supports_workspace_tools=True,
    )

    def __init__(
        self,
        options: dict[str, Any] | None = None,
        handler: Callable[[FrontierTurnRequest], FrontierTurnResult] | None = None,
    ) -> None:
        super().__init__(options)
        self._handler = handler

    def is_available(self) -> tuple[bool, str]:
        return True, "in-process deterministic mock"

    def run_turn(
        self,
        request: FrontierTurnRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> FrontierTurnResult:
        if on_event is not None:
            on_event(
                {
                    "type": "frontier_cli_started",
                    "stage": request.stage,
                    "provider": self.name,
                    "model": self.normalize_model(request.model),
                    "effort": self.normalize_effort(request.effort),
                    "skill": request.skill_name,
                }
            )
        if self._handler is not None:
            return self._handler(request)

        # Fallback minimal deterministic payload when used without a custom handler.
        return FrontierTurnResult(
            provider=self.name,
            model=self.normalize_model(request.model),
            effort=self.normalize_effort(request.effort),
            payload={"status": "ok", "stage": request.stage},
            conversation_id=request.session_id or "mock-conv-001",
            usage=TokenUsage(prompt_tokens=1200, completion_tokens=450, estimated_cost_usd=0.02),
            duration_seconds=0.15,
            skill_used=request.skill_name,
        )
