"""Generic custom-command UAT provider and deterministic mock provider for tests/demo."""

from __future__ import annotations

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
from software_factory.uat.base import ExternalUATProvider, extract_verdict_from_text
from software_factory.uat.models import (
    ExternalUATRequest,
    ExternalUATRunResult,
    ExternalUATVerdict,
    UATCriterionCheck,
    UATProviderError,
)


class CustomCommandUATProvider(ExternalUATProvider):
    """Config-driven provider for integrating any external CLI tool via command templates.

    Example in `factory.yml`:
        external_uat:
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

    Supported template placeholders:
      `{prompt}`, `{prompt_file}`, `{schema_file}`, `{model}`, `{effort}`,
      `{skill_name}`, `{skill_path}`, `{issue_number}`, `{pr_number}`,
      `{worktree}`, `{repo}`
    """

    name: str = "command"
    default_model: str = "default"
    default_effort: str = "high"

    def _raw_template(self) -> list[str]:
        raw = self.options.get("command")
        if isinstance(raw, list) and raw:
            return [str(part) for part in raw]
        raise UATProviderError(
            "Custom command UAT provider requires a non-empty `command` list in "
            "`external_uat.providers.command.command`."
        )

    def is_available(self) -> tuple[bool, str]:
        try:
            template = self._raw_template()
        except UATProviderError as exc:
            return False, str(exc)
        executable = template[0]
        if Path(executable).is_file() or shutil.which(executable):
            return True, executable
        return False, f"Custom UAT command executable '{executable}' not found on PATH."

    def run_uat(
        self,
        request: ExternalUATRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> ExternalUATRunResult:
        template = self._raw_template()
        model = self.normalize_model(request.settings.model)
        effort = self.normalize_effort(request.settings.effort)

        with (
            tempfile.NamedTemporaryFile(
                mode="w", suffix=".txt", prefix="sf_uat_prompt_", delete=False, encoding="utf-8"
            ) as pf,
            tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", prefix="sf_uat_schema_", delete=False, encoding="utf-8"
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
                "pr_number": str(request.pr.number),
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
                        "type": "uat_cli_started",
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
                raise UATProviderError(
                    f"Custom UAT executable '{cmd[0]}' not found: {exc}"
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise UATProviderError(
                    f"Custom UAT command timed out after {request.settings.timeout_seconds}s."
                ) from exc

            duration = round(time.monotonic() - started, 3)
            if proc.returncode != 0:
                detail = proc.stderr.strip() or proc.stdout.strip()[-400:] or f"exit {proc.returncode}"
                raise UATProviderError(
                    f"Custom UAT command failed (exit {proc.returncode}): {detail}"
                )

            verdict = extract_verdict_from_text(proc.stdout)
            return ExternalUATRunResult(
                verdict=verdict,
                provider=self.name,
                model=model,
                effort=effort,
                skill_name=replacements["skill_name"],
                skill_path=request.settings.skill.path if request.settings.skill else None,
                command=[cmd[0], *[c if len(c) <= 120 else f"{c[:117]}..." for c in cmd[1:]]],
                exit_code=proc.returncode,
                duration_seconds=duration,
                raw_stdout=proc.stdout,
                raw_stderr=proc.stderr,
                usage=TokenUsage(),
            )
        finally:
            prompt_path.unlink(missing_ok=True)
            schema_path.unlink(missing_ok=True)


class MockExternalUATProvider(ExternalUATProvider):
    """Deterministic in-process provider for tests, sandbox runs, and `--demo` mode."""

    name: str = "mock"
    default_model: str = "gemini-4-neon"
    default_effort: str = "high"

    def __init__(
        self,
        options: dict[str, Any] | None = None,
        handler: Callable[[ExternalUATRequest], ExternalUATVerdict] | None = None,
    ) -> None:
        super().__init__(options)
        self._handler = handler
        self.calls: list[ExternalUATRequest] = []

    def is_available(self) -> tuple[bool, str]:
        return True, "mock (in-process)"

    def run_uat(
        self,
        request: ExternalUATRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> ExternalUATRunResult:
        self.calls.append(request)
        model = self.normalize_model(request.settings.model)
        effort = self.normalize_effort(request.settings.effort)

        if self._handler is not None:
            verdict = self._handler(request)
        else:
            decision = str(self.options.get("decision") or "approve")
            feedback = str(self.options.get("feedback") or "")
            summary = str(
                self.options.get("summary")
                or (
                    "All acceptance criteria verified and PR approved for merge."
                    if decision == "approve"
                    else "Changes requested by mock UAT reviewer."
                )
            )
            criteria = [
                UATCriterionCheck(
                    criterion=ac,
                    passed=(decision == "approve"),
                    evidence="Verified by mock UAT provider."
                    if decision == "approve"
                    else "Requires follow-up rework.",
                )
                for ac in request.metadata.acceptance_criteria
            ]
            verdict = ExternalUATVerdict(
                decision="approve" if decision == "approve" else "request_changes",
                summary=summary,
                feedback=feedback
                if decision != "approve"
                else "",
                criteria_results=criteria,
                checks_run=["mock-uat-verification"],
                confidence="high",
            )

        return ExternalUATRunResult(
            verdict=verdict,
            provider=self.name,
            model=model,
            effort=effort,
            skill_name=request.settings.skill.name if request.settings.skill else "",
            skill_path=request.settings.skill.path if request.settings.skill else None,
            command=["mock-uat", "--model", model, "--effort", effort],
            exit_code=0,
            duration_seconds=0.05,
            raw_stdout=verdict.model_dump_json(indent=2),
            usage=TokenUsage(),
        )
