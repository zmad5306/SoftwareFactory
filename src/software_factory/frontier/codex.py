"""OpenAI Codex CLI (`codex exec`) frontier provider with session resume, JSON schema, and JSONL telemetry."""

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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from software_factory.config import DEFAULT_CODEX_MODEL, DEFAULT_UAT_EFFORT
from software_factory.frontier.base import (
    FrontierProvider,
    FrontierProviderError,
    FrontierTurnRequest,
    FrontierTurnResult,
    ProviderCapabilities,
    extract_json_object_from_text,
)
from software_factory.models import TokenUsage

CODEX_MODEL_ALIASES: dict[str, str] = {
    "default": "default",
    "auto": "default",
}

CODEX_EFFORT_ALIASES: dict[str, str] = {
    "minimal": "minimal",
    "min": "minimal",
    "low": "low",
    "medium": "medium",
    "med": "medium",
    "high": "high",
    "extra": "xhigh",
    "extra-high": "xhigh",
    "extra_high": "xhigh",
    "extra high": "xhigh",
    "xhigh": "xhigh",
    # Map cross-provider `max` to Codex's highest reasoning effort level.
    "max": "xhigh",
}


def normalize_codex_model(model: str | None, default_model: str = DEFAULT_CODEX_MODEL) -> str:
    """Resolve Codex model aliases (`default`/`auto`) or pass through explicit model slugs."""
    cleaned = (model or "").strip()
    if not cleaned:
        return default_model
    return CODEX_MODEL_ALIASES.get(cleaned.lower(), cleaned)


def normalize_codex_effort(effort: str | None, default_effort: str = DEFAULT_UAT_EFFORT) -> str:
    """Validate and normalize Codex `model_reasoning_effort` levels."""
    cleaned = (effort or "").strip().lower()
    if not cleaned:
        return default_effort
    if cleaned in CODEX_EFFORT_ALIASES:
        return CODEX_EFFORT_ALIASES[cleaned]
    valid = ", ".join(sorted(set(CODEX_EFFORT_ALIASES.values())))
    raise ValueError(f"Unsupported Codex effort '{effort}'. Valid levels: {valid}")


def extract_codex_usage(event: dict[str, Any]) -> TokenUsage:
    """Extract `TokenUsage` from a Codex `turn.completed` JSONL event."""
    raw = event.get("usage")
    if not isinstance(raw, dict):
        return TokenUsage()
    input_tokens = int(raw.get("input_tokens") or raw.get("prompt_tokens") or 0)
    cached_tokens = int(raw.get("cached_input_tokens") or raw.get("cached_tokens") or 0)
    output_tokens = int(raw.get("output_tokens") or raw.get("completion_tokens") or 0)
    cost = float(raw.get("estimated_cost_usd") or raw.get("cost_usd") or 0.0)
    return TokenUsage(
        prompt_tokens=input_tokens,
        cached_tokens=cached_tokens,
        completion_tokens=output_tokens,
        estimated_cost_usd=round(cost, 6),
    )


def build_codex_cli_command(
    *,
    binary: str,
    model: str,
    effort: str,
    options: dict[str, Any],
    json_events: bool = True,
    schema_path: Path | None = None,
    output_last_message_path: Path | None = None,
    session_id: str | None = None,
    default_sandbox: str = "read-only",
) -> list[str]:
    """Construct a headless `codex exec` (or `codex exec resume`) command reading prompt from stdin (`-`)."""
    resuming = bool(session_id and session_id.strip())
    cmd: list[str] = [binary, "exec"]
    if resuming:
        cmd.append("resume")

    if json_events:
        cmd.append("--json")

    if model and model.lower() != "default":
        cmd.extend(["--model", model])

    if effort:
        cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])

    approval_policy = str(options.get("approval_policy") or "").strip()
    if approval_policy:
        cmd.extend(["-c", f'approval_policy="{approval_policy}"'])

    bypass = bool(
        options.get("dangerously_bypass_approvals_and_sandbox", False)
        or options.get("dangerously_skip_permissions", False)
    )
    if bypass:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    elif not resuming:
        # `codex exec resume` restores the session's sandbox and does not accept `--sandbox`.
        sandbox = str(options.get("sandbox") or default_sandbox or "").strip()
        if sandbox:
            cmd.extend(["--sandbox", sandbox])

    # `--output-schema` is supported on `codex exec`; omit on `codex exec resume` for compatibility
    # across Codex CLI versions where `exec resume` only accepts `-o` (schema is also in the prompt).
    if schema_path is not None and not resuming:
        cmd.extend(["--output-schema", str(schema_path)])

    if output_last_message_path is not None:
        cmd.extend(["-o", str(output_last_message_path)])

    if bool(options.get("skip_git_repo_check", False)):
        cmd.append("--skip-git-repo-check")

    if bool(options.get("ephemeral", False)):
        cmd.append("--ephemeral")

    profile = options.get("profile")
    if profile is not None and str(profile).strip() and not resuming:
        cmd.extend(["--profile", str(profile).strip()])

    extra_args = options.get("extra_args")
    if isinstance(extra_args, list):
        cmd.extend(str(a) for a in extra_args if str(a).strip())

    if resuming and session_id is not None:
        cmd.append(session_id.strip())

    # Read prompt from stdin via `-` to avoid OS argv length limits on large diffs/contexts.
    cmd.append("-")
    return cmd


@dataclass
class CodexStreamParseState:
    """Accumulated state parsed from a `codex exec --json` JSONL stream."""

    thread_id: str = ""
    last_agent_message: str = ""
    usage: TokenUsage = field(default_factory=TokenUsage)
    error_message: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)


def summarize_codex_event(ev: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a `codex exec --json` JSONL event into clean UI telemetry."""
    ev_type = str(ev.get("type") or "").strip().lower()
    if not ev_type:
        return None

    if ev_type in {"item.started", "item.updated", "item.completed"}:
        item = ev.get("item")
        if not isinstance(item, dict):
            return None
        item_type = str(item.get("type") or "").strip().lower()
        status = "ok" if ev_type == "item.completed" else "running"

        if item_type == "command_execution":
            command = str(item.get("command") or "").strip()[:120]
            label = f"shell: {command}" if command else "shell command"
            return {"kind": "tool", "label": label, "tool": "command_execution", "status": status}
        if item_type == "file_change":
            changes = item.get("changes")
            preview = ""
            if isinstance(changes, list) and changes:
                paths = [
                    str(c.get("path") or "")
                    for c in changes[:3]
                    if isinstance(c, dict) and c.get("path")
                ]
                preview = ", ".join(paths)
            label = f"file_change: {preview}" if preview else "file_change"
            return {"kind": "tool", "label": label[:140], "tool": "file_change", "status": status}
        if item_type == "mcp_tool_call":
            server = str(item.get("server") or "").strip()
            tool = str(item.get("tool") or "mcp").strip()
            name = f"{server}/{tool}" if server else tool
            return {"kind": "tool", "label": name[:140], "tool": name, "status": status}
        if item_type == "web_search":
            query = str(item.get("query") or "").strip()[:120]
            label = f"web_search: {query}" if query else "web_search"
            return {"kind": "tool", "label": label, "tool": "web_search", "status": status}
        if item_type == "reasoning":
            text = str(item.get("text") or "").strip()
            if text:
                return {"kind": "status", "label": text[:160], "status": status}
    return None


def ingest_codex_jsonl_line(
    line: str,
    state: CodexStreamParseState,
) -> dict[str, Any] | None:
    """Parse one JSONL line from `codex exec --json`, updating `state` and returning any UI event."""
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        ev = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(ev, dict):
        return None

    ev_type = str(ev.get("type") or "").strip().lower()
    if ev_type == "thread.started":
        tid = str(ev.get("thread_id") or "").strip()
        if tid:
            state.thread_id = tid
    elif ev_type == "turn.completed":
        turn_usage = extract_codex_usage(ev)
        if turn_usage.total_tokens > 0 or turn_usage.estimated_cost_usd > 0:
            state.usage = state.usage.add(turn_usage)
    elif ev_type == "turn.failed":
        err = ev.get("error")
        if isinstance(err, dict) and err.get("message"):
            state.error_message = str(err["message"]).strip()
        elif isinstance(err, str) and err.strip():
            state.error_message = err.strip()
        elif ev.get("message"):
            state.error_message = str(ev["message"]).strip()
        else:
            state.error_message = "Codex turn failed."
    elif ev_type == "error":
        msg = str(ev.get("message") or "").strip()
        if msg:
            state.error_message = msg
    elif ev_type == "item.completed":
        item = ev.get("item")
        if isinstance(item, dict):
            item_type = str(item.get("type") or "").strip().lower()
            if item_type == "agent_message":
                text = str(item.get("text") or "").strip()
                if text:
                    state.last_agent_message = text
            elif item_type == "error":
                msg = str(item.get("message") or item.get("text") or "").strip()
                if msg:
                    state.error_message = msg

    summary = summarize_codex_event(ev)
    if summary is not None:
        state.events.append(summary)
    return summary


def parse_codex_jsonl_output(stdout: str) -> CodexStreamParseState:
    """Parse complete `codex exec --json` stdout into a `CodexStreamParseState`."""
    state = CodexStreamParseState()
    for line in stdout.splitlines():
        ingest_codex_jsonl_line(line, state)
    return state


def read_last_message_file(path: Path | None) -> str:
    """Read and return the contents of Codex's `-o` last-message file if non-empty."""
    if path is None or not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


class CodexFrontierProvider(FrontierProvider):
    """Frontier agent driver powered by OpenAI Codex CLI (`codex exec`).

    Supports:
      - Stateful multi-turn sessions via `codex exec resume <thread_id>`
      - Strict structured output via `--output-schema <path>` and `-o <last_msg_path>`
      - Live JSONL tool-call telemetry and token accounting via `--json`
      - Native `AGENTS.md` and `.agents/skills/` discovery from worktree CWD
    """

    name: str = "codex"
    default_model: str = DEFAULT_CODEX_MODEL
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
        return str(self.options.get("binary") or "codex")

    @property
    def use_stream_json(self) -> bool:
        return bool(self.options.get("stream_json", True))

    @property
    def allow_resume(self) -> bool:
        return bool(self.options.get("resume_sessions", True))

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
        request: FrontierTurnRequest,
        *,
        schema_path: Path | None = None,
        output_last_message_path: Path | None = None,
    ) -> tuple[list[str], str, str]:
        model = self.normalize_model(request.model)
        effort = self.normalize_effort(request.effort)
        default_sandbox = "read-only" if request.read_only else "workspace-write"
        cmd = build_codex_cli_command(
            binary=self.binary,
            model=model,
            effort=effort,
            options=self.options,
            json_events=self.use_stream_json,
            schema_path=schema_path,
            output_last_message_path=output_last_message_path,
            session_id=request.session_id if self.allow_resume else None,
            default_sandbox=default_sandbox,
        )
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
                mode="w", suffix=".json", prefix="sf_codex_schema_", delete=False, encoding="utf-8"
            ) as sf:
                json.dump(request.json_schema, sf, indent=2)
                schema_path = Path(sf.name)

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", prefix="sf_codex_last_", delete=False, encoding="utf-8"
        ) as lf:
            last_msg_path = Path(lf.name)

        try:
            cmd, model, effort = self.build_command(
                request,
                schema_path=schema_path,
                output_last_message_path=last_msg_path,
            )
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
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    env=env,
                )
            except FileNotFoundError as exc:
                raise FrontierProviderError(
                    f"Codex CLI executable '{self.binary}' not found: {exc}"
                ) from exc

            def _write_stdin() -> None:
                assert proc.stdin is not None
                with contextlib.suppress(BrokenPipeError, OSError):
                    proc.stdin.write(request.prompt)
                    proc.stdin.close()

            stdin_thread = threading.Thread(target=_write_stdin, daemon=True)
            stdin_thread.start()

            stdout_lines: list[str] = []
            stderr_chunks: list[str] = []
            state = CodexStreamParseState(thread_id=request.session_id or "")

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
                if self.use_stream_json:
                    summary = ingest_codex_jsonl_line(raw_line, state)
                    if summary is not None and on_event is not None:
                        on_event(
                            {
                                "type": "frontier_activity",
                                "stage": request.stage,
                                **summary,
                            }
                        )

            proc.wait()
            stdin_thread.join(timeout=2.0)
            stderr_thread.join(timeout=2.0)
            watchdog_thread.join(timeout=0.5)

            duration = round(time.monotonic() - started, 3)
            stdout = "".join(stdout_lines)
            stderr = "".join(stderr_chunks)
            last_msg = read_last_message_file(last_msg_path)

            if cancel_event is not None and cancel_event.is_set():
                raise FrontierProviderError("Frontier grooming stage canceled by user.")
            if timeout_val is not None and duration >= timeout_val and proc.returncode != 0:
                raise FrontierProviderError(
                    f"Codex frontier turn timed out after {request.timeout_seconds}s."
                )
            if state.error_message and proc.returncode != 0:
                raise FrontierProviderError(
                    f"Codex CLI exited with code {proc.returncode}: {state.error_message}"
                )
            if proc.returncode != 0 and not last_msg and not state.last_agent_message and not stdout.strip():
                raise FrontierProviderError(
                    f"Codex CLI exited with code {proc.returncode}: {stderr.strip()[:600]}"
                )

            answer_text = last_msg or state.last_agent_message or stdout or stderr
            payload_obj = extract_json_object_from_text(
                answer_text,
                required_keys=request.required_keys,
            )

            return FrontierTurnResult(
                provider=self.name,
                model=model,
                effort=effort,
                payload=payload_obj,
                raw_text=last_msg or state.last_agent_message or stdout,
                conversation_id=state.thread_id,
                usage=state.usage,
                duration_seconds=duration,
                command=cmd,
                raw_stdout=stdout,
                raw_stderr=stderr,
                skill_used=request.skill_name,
                events=state.events,
            )
        finally:
            if schema_path is not None:
                with contextlib.suppress(OSError):
                    schema_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                last_msg_path.unlink(missing_ok=True)
