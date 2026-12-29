"""Antigravity CLI (`agy`) frontier provider with session resume and live stream-json support."""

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

from software_factory.config import DEFAULT_UAT_EFFORT, DEFAULT_UAT_MODEL
from software_factory.frontier.base import (
    FrontierProvider,
    FrontierProviderError,
    FrontierTurnRequest,
    FrontierTurnResult,
    ProviderCapabilities,
    extract_json_object_from_payload,
    extract_json_object_from_text,
)
from software_factory.models import TokenUsage
from software_factory.uat.antigravity import (
    _EFFORT_SUFFIXES,
    ANTIGRAVITY_EFFORT_ALIASES,
    ANTIGRAVITY_MODEL_ALIASES,
    _extract_usage,
)


def _summarize_stream_event(ev: dict[str, Any]) -> dict[str, Any] | None:
    """Convert raw `agy --output-format stream-json` NDJSON objects into clean UI telemetry."""
    ev_type = str(ev.get("type") or ev.get("event") or "").strip().lower()
    if not ev_type:
        return None

    tool_name = str(
        ev.get("tool")
        or ev.get("tool_name")
        or (ev.get("tool_call") or {}).get("name", "")
        or ""
    ).strip()
    if tool_name or "tool" in ev_type:
        args = ev.get("args") or ev.get("input") or (ev.get("tool_call") or {}).get("arguments")
        arg_preview = ""
        if isinstance(args, dict):
            for key in ("path", "file", "file_path", "command", "query", "pattern", "AbsolutePath"):
                if key in args and args[key]:
                    arg_preview = str(args[key])[:120]
                    break
        elif isinstance(args, str):
            arg_preview = args[:120]
        label = f"{tool_name or 'tool'}{f': {arg_preview}' if arg_preview else ''}"
        return {
            "kind": "tool",
            "label": label,
            "tool": tool_name or "tool",
            "status": "ok" if "result" in ev_type or "end" in ev_type else "running",
        }

    if ev_type in {"message", "assistant", "delta", "status", "thinking", "progress"}:
        snippet = str(ev.get("message") or ev.get("status") or ev.get("summary") or "").strip()
        if snippet:
            return {"kind": "status", "label": snippet[:160], "status": "running"}

    return None


class AntigravityFrontierProvider(FrontierProvider):
    """Frontier agent driver powered by Google Antigravity CLI (`agy`).

    Supports:
      - Stateful multi-turn sessions via `--resume <conversation_id>`
      - Strict structured output via `--json-schema <path>`
      - Live NDJSON tool-call telemetry via `--output-format stream-json`
      - Native `.agents/skills/` and `AGENTS.md` discovery from the worktree CWD
    """

    name: str = "antigravity"
    default_model: str = DEFAULT_UAT_MODEL
    default_effort: str = DEFAULT_UAT_EFFORT
    capabilities: ProviderCapabilities = ProviderCapabilities(
        supports_session_resume=True,
        supports_json_schema=True,
        supports_stream_events=True,
        supports_native_skills=True,
        supports_workspace_tools=True,
    )

    @property
    def binary(self) -> str:
        return str(self.options.get("binary") or "agy")

    @property
    def use_stream_json(self) -> bool:
        return bool(self.options.get("stream_json", True))

    @property
    def allow_resume(self) -> bool:
        return bool(self.options.get("resume_sessions", True))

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
            "Install `agy` and authenticate on the host machine.",
        )

    def build_command(
        self,
        request: FrontierTurnRequest,
        *,
        schema_path: Path | None,
    ) -> tuple[list[str], str, str]:
        model = self.normalize_model(request.model)
        effort = self.normalize_effort(request.effort)
        output_fmt = "stream-json" if self.use_stream_json else "json"

        cmd: list[str] = [
            self.binary,
            "-p",
            request.prompt,
            "--output-format",
            output_fmt,
        ]
        if schema_path is not None:
            cmd.extend(["--json-schema", str(schema_path)])

        if request.session_id and self.allow_resume:
            cmd.extend(["--resume", request.session_id.strip()])

        if model:
            cmd.extend(["--model", model])

        model_lower = model.lower()
        has_embedded_effort = any(model_lower.endswith(sfx) for sfx in _EFFORT_SUFFIXES)
        if effort and "orchestrator" not in model_lower and not has_embedded_effort:
            cmd.extend(["--effort", effort])

        mode = str(self.options.get("mode") or "auto").strip()
        if mode:
            cmd.extend(["--mode", mode])

        if bool(self.options.get("sandbox", False)):
            cmd.append("--sandbox")
        if bool(self.options.get("dangerously_skip_permissions", False)):
            cmd.append("--dangerously-skip-permissions")

        agent = self.options.get("agent")
        if agent is not None and str(agent).strip():
            cmd.extend(["--agent", str(agent).strip()])

        timeout_seconds = int(request.timeout_seconds or 0)
        if timeout_seconds > 0:
            cmd.extend(["--print-timeout", f"{timeout_seconds}s"])

        extra_args = self.options.get("extra_args")
        if isinstance(extra_args, list):
            cmd.extend(str(a) for a in extra_args if str(a).strip())

        return cmd, model, effort

    def run_turn(
        self,
        request: FrontierTurnRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> FrontierTurnResult:
        available, detail = self.is_available()
        if not available:
            raise FrontierProviderError(detail)

        schema_path: Path | None = None
        if request.json_schema is not None:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", prefix="sf_frontier_schema_", delete=False, encoding="utf-8"
            ) as sf:
                json.dump(request.json_schema, sf, indent=2)
                schema_path = Path(sf.name)

        try:
            cmd, model, effort = self.build_command(request, schema_path=schema_path)
            if on_event is not None:
                on_event(
                    {
                        "type": "frontier_cli_started",
                        "stage": request.stage,
                        "provider": self.name,
                        "model": model,
                        "effort": effort,
                        "skill": request.skill_name,
                        "resumed_session": bool(request.session_id and self.allow_resume),
                    }
                )

            env = os.environ.copy()
            env_overrides = self.options.get("env")
            if isinstance(env_overrides, dict):
                for k, v in env_overrides.items():
                    env[str(k)] = str(v)

            started = time.monotonic()
            timeout_val = float(request.timeout_seconds) if request.timeout_seconds > 0 else None

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(request.worktree_path),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    env=env,
                )
            except FileNotFoundError as exc:
                raise FrontierProviderError(
                    f"Antigravity CLI executable '{self.binary}' not found: {exc}"
                ) from exc

            stdout_lines: list[str] = []
            stderr_chunks: list[str] = []
            collected_events: list[dict[str, Any]] = []
            conversation_id = request.session_id or ""
            usage = TokenUsage()
            final_envelope: dict[str, Any] | None = None

            def _read_stderr() -> None:
                assert proc.stderr is not None
                for line in proc.stderr:
                    stderr_chunks.append(line)

            stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
            stderr_thread.start()

            def _watchdog() -> None:
                while proc.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        with contextlib.suppress(OSError):
                            proc.terminate()
                        time.sleep(1.0)
                        if proc.poll() is None:
                            with contextlib.suppress(OSError):
                                proc.kill()
                        return
                    if timeout_val is not None and (time.monotonic() - started) > timeout_val:
                        with contextlib.suppress(OSError):
                            proc.terminate()
                        time.sleep(1.0)
                        if proc.poll() is None:
                            with contextlib.suppress(OSError):
                                proc.kill()
                        return
                    time.sleep(0.2)

            watchdog_thread = threading.Thread(target=_watchdog, daemon=True)
            watchdog_thread.start()

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                stdout_lines.append(raw_line)
                line = raw_line.strip()
                if not line:
                    continue
                if self.use_stream_json and line.startswith("{"):
                    try:
                        parsed_ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed_ev, dict):
                        cid = str(
                            parsed_ev.get("conversation_id")
                            or parsed_ev.get("session_id")
                            or ""
                        ).strip()
                        if cid:
                            conversation_id = cid
                        ev_usage = _extract_usage(parsed_ev)
                        if ev_usage.total_tokens > 0 or ev_usage.estimated_cost_usd > 0:
                            usage = ev_usage
                        if any(
                            k in parsed_ev
                            for k in ("structured_output", "result", "response", "payload")
                        ) or (
                            request.required_keys
                            and all(k in parsed_ev for k in request.required_keys)
                        ):
                            final_envelope = parsed_ev
                        summary = _summarize_stream_event(parsed_ev)
                        if summary is not None:
                            collected_events.append(summary)
                            if on_event is not None:
                                on_event(
                                    {
                                        "type": "frontier_activity",
                                        "stage": request.stage,
                                        **summary,
                                    }
                                )

            proc.wait()
            stderr_thread.join(timeout=2.0)
            watchdog_thread.join(timeout=0.5)

            duration = round(time.monotonic() - started, 3)
            stdout = "".join(stdout_lines)
            stderr = "".join(stderr_chunks)

            if cancel_event is not None and cancel_event.is_set():
                raise FrontierProviderError("Frontier grooming stage canceled by user.")
            if timeout_val is not None and duration >= timeout_val and proc.returncode != 0:
                raise FrontierProviderError(
                    f"Antigravity frontier turn timed out after {request.timeout_seconds}s."
                )
            if proc.returncode != 0 and not stdout.strip():
                raise FrontierProviderError(
                    f"Antigravity CLI exited with code {proc.returncode}: {stderr.strip()[:600]}"
                )

            payload_obj: dict[str, Any] | None = None
            if final_envelope is not None:
                with contextlib.suppress(FrontierProviderError):
                    payload_obj = extract_json_object_from_payload(
                        final_envelope,
                        required_keys=request.required_keys,
                    )

            if payload_obj is None:
                # Try parsing whole stdout as single JSON envelope (for `--output-format json`)
                try:
                    whole = json.loads(stdout.strip())
                    if isinstance(whole, dict):
                        cid = str(
                            whole.get("conversation_id") or whole.get("session_id") or ""
                        ).strip()
                        if cid:
                            conversation_id = cid
                        whole_usage = _extract_usage(whole)
                        if whole_usage.total_tokens > 0 or whole_usage.estimated_cost_usd > 0:
                            usage = whole_usage
                        payload_obj = extract_json_object_from_payload(
                            whole,
                            required_keys=request.required_keys,
                        )
                except (json.JSONDecodeError, FrontierProviderError):
                    pass

            if payload_obj is None:
                payload_obj = extract_json_object_from_text(
                    stdout or stderr,
                    required_keys=request.required_keys,
                )

            sanitized_cmd = [cmd[0], "-p", "<prompt>", *cmd[3:]]
            return FrontierTurnResult(
                provider=self.name,
                model=model,
                effort=effort,
                payload=payload_obj,
                raw_text=stdout,
                conversation_id=conversation_id,
                usage=usage,
                duration_seconds=duration,
                command=sanitized_cmd,
                raw_stdout=stdout,
                raw_stderr=stderr,
                skill_used=request.skill_name,
                events=collected_events,
            )
        finally:
            if schema_path is not None:
                with contextlib.suppress(OSError):
                    schema_path.unlink(missing_ok=True)
