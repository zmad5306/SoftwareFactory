"""Generic custom-command rescope provider and deterministic mock provider for tests/demo."""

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

from software_factory.models import TokenUsage
from software_factory.rescope.base import RescopeProvider, extract_rescope_plan_from_text
from software_factory.rescope.models import (
    RescopedChildIssue,
    RescopePlan,
    RescopeProviderError,
    RescopeRequest,
    RescopeRunResult,
)


class CustomCommandRescopeProvider(RescopeProvider):
    """Config-driven rescope provider for integrating any external CLI tool via command templates.

    Example in `factory.yml`:
        rescope:
          enabled: true
          provider: "command"
          providers:
            command:
              command:
                - "claude"
                - "-p"
                - "{prompt}"
                - "--model"
                - "{model}"
                - "--output-format"
                - "json"

    Supported placeholders:
      `{prompt}`, `{prompt_file}`, `{schema_file}`, `{model}`, `{effort}`,
      `{skill_name}`, `{skill_path}`, `{issue_number}`, `{worktree}`, `{repo}`
    """

    name: str = "command"
    default_model: str = "default"
    default_effort: str = "high"

    def _raw_template(self) -> list[str]:
        raw = self.options.get("command")
        if isinstance(raw, list) and raw:
            return [str(part) for part in raw]
        raise RescopeProviderError(
            "Custom command rescope provider requires a non-empty `command` list in "
            "`rescope.providers.command.command`."
        )

    def is_available(self) -> tuple[bool, str]:
        try:
            template = self._raw_template()
        except RescopeProviderError as exc:
            return False, str(exc)
        executable = template[0]
        if Path(executable).is_file() or shutil.which(executable):
            return True, executable
        return False, f"Custom rescope command executable '{executable}' not found on PATH."

    def run_rescope(
        self,
        request: RescopeRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> RescopeRunResult:
        template = self._raw_template()
        model = self.normalize_model(request.settings.model)
        effort = self.normalize_effort(request.settings.effort)

        with (
            tempfile.NamedTemporaryFile(
                mode="w", suffix=".txt", prefix="sf_rescope_prompt_", delete=False, encoding="utf-8"
            ) as pf,
            tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", prefix="sf_rescope_schema_", delete=False, encoding="utf-8"
            ) as sf,
        ):
            pf.write(request.prompt)
            prompt_path = Path(pf.name)
            json.dump(request.json_schema, sf, indent=2)
            schema_path = Path(sf.name)

        try:
            replacements = {
                "prompt": request.prompt,
                "prompt_file": str(prompt_path),
                "schema_file": str(schema_path),
                "model": model,
                "effort": effort,
                "skill_name": request.settings.skill.name if request.settings.skill else "",
                "skill_path": (request.settings.skill.path or "") if request.settings.skill else "",
                "issue_number": str(request.issue.number),
                "worktree": str(request.worktree_path),
                "repo": request.repo_name,
            }

            def _substitute(part: str) -> str:
                out = part
                for key, val in replacements.items():
                    out = out.replace(f"{{{key}}}", val)
                return out

            cmd = [_substitute(part) for part in template]

            if on_event is not None:
                on_event(
                    {
                        "type": "rescope_cli_started",
                        "provider": self.name,
                        "model": model,
                        "effort": effort,
                        "skill": replacements["skill_name"],
                        "binary": cmd[0],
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
                    f"Custom rescope executable '{cmd[0]}' not found: {exc}"
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise RescopeProviderError(
                    f"Custom rescope command timed out after {request.settings.timeout_seconds}s."
                ) from exc

            duration = round(time.monotonic() - started, 3)
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            if proc.returncode != 0 and not stdout.strip():
                raise RescopeProviderError(
                    f"Custom rescope command exited with code {proc.returncode}: {stderr.strip()[:600]}"
                )

            plan = extract_rescope_plan_from_text(stdout or stderr)
            return RescopeRunResult(
                provider=self.name,
                model=model,
                effort=effort,
                plan=plan,
                usage=TokenUsage(),
                duration_seconds=duration,
                command=cmd,
                raw_stdout=stdout,
                raw_stderr=stderr,
                skill_used=replacements["skill_name"],
            )
        finally:
            with contextlib.suppress(OSError):
                prompt_path.unlink(missing_ok=True)
                schema_path.unlink(missing_ok=True)


class MockRescopeProvider(RescopeProvider):
    """Deterministic in-process rescope provider for unit tests and demos."""

    name: str = "mock"
    default_model: str = "mock-planner"
    default_effort: str = "high"

    def __init__(
        self,
        options: dict[str, Any] | None = None,
        handler: Callable[[RescopeRequest], RescopeRunResult] | None = None,
    ) -> None:
        super().__init__(options)
        self._handler = handler

    def is_available(self) -> tuple[bool, str]:
        return True, "in-process mock rescope provider"

    def run_rescope(
        self,
        request: RescopeRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> RescopeRunResult:
        del on_event
        if self._handler is not None:
            return self._handler(request)

        model = self.normalize_model(request.settings.model)
        effort = self.normalize_effort(request.settings.effort)
        plan = RescopePlan(
            decision="split",
            rationale=f"Split oversized issue #{request.issue.number} into two atomic slices.",
            children=[
                RescopedChildIssue(
                    key="part-1",
                    title=f"{request.issue.title} — Part 1 (Core)",
                    summary="Implement the core foundational module and unit tests.",
                    acceptance_criteria=[
                        "Core module compiles cleanly with unit tests covering happy path and errors."
                    ],
                    out_of_scope=["Integration harness (covered in Part 2)"],
                ),
                RescopedChildIssue(
                    key="part-2",
                    title=f"{request.issue.title} — Part 2 (Integration & Verification)",
                    summary="Add integration verification on top of Part 1.",
                    acceptance_criteria=[
                        "Integration tests verify end-to-end behavior against Part 1."
                    ],
                    depends_on_keys=["part-1"],
                ),
            ],
            terminal_keys=["part-2"],
        )
        return RescopeRunResult(
            provider=self.name,
            model=model,
            effort=effort,
            plan=plan,
            usage=TokenUsage(prompt_tokens=300, completion_tokens=150),
            duration_seconds=0.01,
            raw_stdout=plan.model_dump_json(),
            skill_used=request.settings.skill.name if request.settings.skill else "",
        )
