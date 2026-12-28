"""Antigravity CLI (`agy`) rescope provider implementation."""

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
from software_factory.uat.antigravity import (
    ANTIGRAVITY_EFFORT_ALIASES,
    ANTIGRAVITY_MODEL_ALIASES,
    _extract_usage,
)


class AntigravityRescopeProvider(RescopeProvider):
    """Issue rescoper driver powered by Google Antigravity CLI (`agy -p ...`)."""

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
        return ANTIGRAVITY_MODEL_ALIASES.get(cleaned.lower(), cleaned)

    def normalize_effort(self, effort: str | None) -> str:
        cleaned = (effort or "").strip().lower()
        if not cleaned:
            return self.default_effort
        if cleaned in ANTIGRAVITY_EFFORT_ALIASES:
            return ANTIGRAVITY_EFFORT_ALIASES[cleaned]
        valid = ", ".join(sorted(set(ANTIGRAVITY_EFFORT_ALIASES.values())))
        raise ValueError(f"Unsupported Antigravity effort '{effort}'. Valid levels: {valid}")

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
        request: RescopeRequest,
        *,
        schema_path: Path,
    ) -> tuple[list[str], str, str]:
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
        if effort:
            cmd.extend(["--effort", effort])

        mode = str(self.options.get("mode") or "auto").strip()
        if mode:
            cmd.extend(["--mode", mode])
        if bool(self.options.get("sandbox", False)):
            cmd.append("--sandbox")
        if bool(self.options.get("dangerously_skip_permissions", False)):
            cmd.append("--dangerously-skip-permissions")

        extra_args = self.options.get("extra_args")
        if isinstance(extra_args, list):
            cmd.extend(str(a) for a in extra_args if str(a).strip())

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

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", prefix="sf_rescope_schema_", delete=False, encoding="utf-8"
        ) as sf:
            json.dump(request.json_schema, sf, indent=2)
            schema_path = Path(sf.name)

        try:
            cmd, model, effort = self.build_command(request, schema_path=schema_path)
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
                    f"Antigravity CLI executable '{self.binary}' not found: {exc}"
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise RescopeProviderError(
                    f"Antigravity rescope timed out after {request.settings.timeout_seconds}s."
                ) from exc

            duration = round(time.monotonic() - started, 3)
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""

            if proc.returncode != 0 and not stdout.strip():
                raise RescopeProviderError(
                    f"Antigravity CLI exited with code {proc.returncode}: {stderr.strip()[:600]}"
                )

            usage = TokenUsage()
            plan = None
            try:
                envelope = json.loads(stdout.strip())
                if isinstance(envelope, dict):
                    usage = _extract_usage(envelope)
                    plan = extract_rescope_plan_from_payload(envelope)
            except (json.JSONDecodeError, RescopeProviderError):
                pass

            if plan is None:
                plan = extract_rescope_plan_from_text(stdout or stderr)

            return RescopeRunResult(
                provider=self.name,
                model=model,
                effort=effort,
                plan=plan,
                usage=usage,
                duration_seconds=duration,
                command=[cmd[0], "-p", "<prompt>", *cmd[3:]],
                raw_stdout=stdout,
                raw_stderr=stderr,
                skill_used=skill_name,
            )
        finally:
            with contextlib.suppress(OSError):
                schema_path.unlink(missing_ok=True)
