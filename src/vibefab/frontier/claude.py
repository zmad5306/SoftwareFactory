"""Claude Code CLI (`claude`) frontier provider with session resume, JSON schema, and stream-json."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from vibefab.config import DEFAULT_CLAUDE_MODEL, DEFAULT_UAT_EFFORT
from vibefab.frontier.base import (
    FrontierProvider,
    FrontierProviderError,
    FrontierTurnRequest,
    FrontierTurnResult,
    ProviderCapabilities,
    extract_json_object_from_payload,
    extract_json_object_from_text,
)
from vibefab.models import TokenUsage

CLAUDE_MODEL_ALIASES: dict[str, str] = {
    "opus": "opus",
    "claude-opus": "opus",
    "sonnet": "sonnet",
    "claude-sonnet": "sonnet",
    "haiku": "haiku",
    "claude-haiku": "haiku",
    "default": "default",
}

CLAUDE_EFFORT_ALIASES: dict[str, str] = {
    "low": "low",
    "medium": "medium",
    "med": "medium",
    "high": "high",
    "extra": "xhigh",
    "extra-high": "xhigh",
    "extra_high": "xhigh",
    "extra high": "xhigh",
    "xhigh": "xhigh",
    "max": "max",
}

_CLAUDE_ERROR_SUBTYPES = frozenset(
    {
        "error",
        "error_max_turns",
        "error_during_execution",
        "error_max_budget_usd",
        "error_max_structured_output_retries",
    }
)


def normalize_claude_model(model: str | None, default_model: str = DEFAULT_CLAUDE_MODEL) -> str:
    """Resolve friendly Claude model aliases or pass through explicit Claude model slugs."""
    cleaned = (model or "").strip()
    if not cleaned:
        return default_model
    return CLAUDE_MODEL_ALIASES.get(cleaned.lower(), cleaned)


def normalize_claude_effort(effort: str | None, default_effort: str = DEFAULT_UAT_EFFORT) -> str:
    """Validate and normalize Claude Code `--effort` levels."""
    cleaned = (effort or "").strip().lower()
    if not cleaned:
        return default_effort
    if cleaned in CLAUDE_EFFORT_ALIASES:
        return CLAUDE_EFFORT_ALIASES[cleaned]
    valid = ", ".join(sorted(set(CLAUDE_EFFORT_ALIASES.values())))
    raise ValueError(f"Unsupported Claude effort '{effort}'. Valid levels: {valid}")


def extract_claude_usage(envelope: dict[str, Any]) -> TokenUsage:
    """Extract `TokenUsage` from a Claude Code `--output-format json` / `stream-json` envelope."""
    raw = envelope.get("usage")
    cost = float(envelope.get("total_cost_usd") or 0.0)
    if not isinstance(raw, dict):
        return TokenUsage(estimated_cost_usd=cost)

    input_tokens = int(raw.get("input_tokens") or raw.get("prompt_tokens") or 0)
    cache_creation = int(raw.get("cache_creation_input_tokens") or 0)
    cache_read = int(
        raw.get("cache_read_input_tokens")
        or raw.get("cached_tokens")
        or raw.get("cache_read_tokens")
        or 0
    )
    # Anthropic `input_tokens` excludes cache_creation and cache_read tokens, while
    # `TokenUsage.uncached_tokens` computes `max(0, prompt_tokens - cached_tokens) + completion`.
    prompt_tokens = input_tokens + cache_creation + cache_read
    completion_tokens = int(raw.get("output_tokens") or raw.get("completion_tokens") or 0)
    if cost <= 0.0:
        cost = float(raw.get("estimated_cost_usd") or raw.get("cost_usd") or 0.0)
    return TokenUsage(
        prompt_tokens=prompt_tokens,
        cached_tokens=cache_read,
        completion_tokens=completion_tokens,
        estimated_cost_usd=round(cost, 6),
    )


def claude_envelope_error(envelope: dict[str, Any]) -> str:
    """Return a descriptive error message if a Claude JSON envelope indicates failure."""
    is_error = bool(envelope.get("is_error", False))
    subtype = str(envelope.get("subtype") or "").strip().lower()
    if not is_error and subtype not in _CLAUDE_ERROR_SUBTYPES:
        return ""
    errors = envelope.get("errors")
    if isinstance(errors, list) and errors:
        return "; ".join(str(e) for e in errors[:5])
    for key in ("error", "result", "message"):
        val = envelope.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return f"subtype={subtype or 'error'}"


def build_claude_cli_command(
    *,
    binary: str,
    prompt: str,
    model: str,
    effort: str,
    options: dict[str, Any],
    output_format: str = "json",
    json_schema: dict[str, Any] | None = None,
    session_id: str | None = None,
    default_permission_mode: str = "",
) -> list[str]:
    """Construct a headless `claude -p ...` argv list for any SoftwareFactory touchpoint."""
    cmd: list[str] = [
        binary,
        "-p",
        prompt,
        "--output-format",
        output_format,
    ]
    if output_format == "stream-json":
        # Claude Code CLI requires `--verbose` whenever `--output-format stream-json` is used with `-p`.
        cmd.append("--verbose")

    if json_schema is not None:
        cmd.extend(["--json-schema", json.dumps(json_schema, separators=(",", ":"))])

    if session_id and session_id.strip():
        cmd.extend(["--resume", session_id.strip()])

    if model and model.lower() != "default":
        cmd.extend(["--model", model])

    if effort:
        cmd.extend(["--effort", effort])

    dangerously_skip = bool(options.get("dangerously_skip_permissions", False))
    permission_mode = str(options.get("permission_mode") or default_permission_mode or "").strip()
    if dangerously_skip:
        cmd.append("--dangerously-skip-permissions")
    elif permission_mode:
        cmd.extend(["--permission-mode", permission_mode])

    allowed_tools = options.get("allowed_tools")
    if isinstance(allowed_tools, list) and allowed_tools:
        cleaned_tools = [str(t).strip() for t in allowed_tools if str(t).strip()]
        if cleaned_tools:
            cmd.extend(["--allowedTools", ",".join(cleaned_tools)])

    disallowed_tools = options.get("disallowed_tools")
    if isinstance(disallowed_tools, list) and disallowed_tools:
        cleaned_disallowed = [str(t).strip() for t in disallowed_tools if str(t).strip()]
        if cleaned_disallowed:
            cmd.extend(["--disallowedTools", ",".join(cleaned_disallowed)])

    max_turns = int(options.get("max_turns") or 0)
    if max_turns > 0:
        cmd.extend(["--max-turns", str(max_turns)])

    max_budget = options.get("max_budget_usd")
    if max_budget is not None and float(max_budget) > 0:
        cmd.extend(["--max-budget-usd", str(max_budget)])

    if bool(options.get("bare", False)):
        cmd.append("--bare")

    agent = options.get("agent")
    if agent is not None and str(agent).strip():
        cmd.extend(["--agent", str(agent).strip()])

    extra_args = options.get("extra_args")
    if isinstance(extra_args, list):
        cmd.extend(str(a) for a in extra_args if str(a).strip())

    return cmd


def sanitize_claude_command(cmd: list[str]) -> list[str]:
    """Redact verbose prompt and inline JSON schema payloads for audit logs."""
    sanitized: list[str] = []
    skip_next_label: str | None = None
    for part in cmd:
        if skip_next_label is not None:
            sanitized.append(skip_next_label)
            skip_next_label = None
            continue
        sanitized.append(part)
        if part in {"-p", "--print"}:
            skip_next_label = "<prompt>"
        elif part == "--json-schema":
            skip_next_label = "<schema>"
    return sanitized


def _summarize_claude_stream_event(ev: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert raw `claude --output-format stream-json --verbose` events into UI telemetry."""
    ev_type = str(ev.get("type") or "").strip().lower()
    if not ev_type:
        return []

    summaries: list[dict[str, Any]] = []
    if ev_type == "assistant":
        message = ev.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "").strip().lower()
                if btype == "tool_use":
                    tool_name = str(block.get("name") or "tool").strip()
                    inp = block.get("input")
                    arg_preview = ""
                    if isinstance(inp, dict):
                        for key in (
                            "file_path",
                            "path",
                            "command",
                            "pattern",
                            "query",
                            "description",
                        ):
                            if inp.get(key):
                                arg_preview = str(inp[key])[:120]
                                break
                    label = f"{tool_name}{f': {arg_preview}' if arg_preview else ''}"
                    summaries.append(
                        {
                            "kind": "tool",
                            "label": label,
                            "tool": tool_name,
                            "status": "running",
                        }
                    )
                elif btype == "thinking":
                    snippet = str(block.get("thinking") or "").strip()
                    if snippet:
                        summaries.append(
                            {
                                "kind": "status",
                                "label": snippet[:160],
                                "status": "running",
                            }
                        )
    elif ev_type == "user":
        message = ev.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    summaries.append(
                        {
                            "kind": "tool",
                            "label": "Tool completed",
                            "tool": "tool",
                            "status": "ok",
                        }
                    )
                    break
    return summaries


class ClaudeFrontierProvider(FrontierProvider):
    """Frontier agent driver powered by Anthropic Claude Code CLI (`claude -p`).

    Supports:
      - Stateful multi-turn sessions via `--resume <session_id>`
      - Strict structured output via `--json-schema <json>` -> `structured_output`
      - Live NDJSON tool-call telemetry via `--output-format stream-json --verbose`
      - Native `CLAUDE.md` and `.claude/skills/` / `.agents/skills/` discovery from worktree CWD
    """

    name: str = "claude"
    default_model: str = DEFAULT_CLAUDE_MODEL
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
        return str(self.options.get("binary") or "claude")

    @property
    def use_stream_json(self) -> bool:
        return bool(self.options.get("stream_json", True))

    @property
    def allow_resume(self) -> bool:
        return bool(self.options.get("resume_sessions", True))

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

    def build_command(
        self,
        request: FrontierTurnRequest,
        *,
        schema_path: Path | None = None,
    ) -> tuple[list[str], str, str]:
        del schema_path  # Claude CLI accepts inline JSON via `--json-schema`.
        model = self.normalize_model(request.model)
        effort = self.normalize_effort(request.effort)
        output_fmt = "stream-json" if self.use_stream_json else "json"
        cmd = build_claude_cli_command(
            binary=self.binary,
            prompt=request.prompt,
            model=model,
            effort=effort,
            options=self.options,
            output_format=output_fmt,
            json_schema=request.json_schema,
            session_id=request.session_id if self.allow_resume else None,
            default_permission_mode="" if request.read_only else "acceptEdits",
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

        cmd, model, effort = self.build_command(request)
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
                f"Claude Code CLI executable '{self.binary}' not found: {exc}"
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
                        parsed_ev.get("session_id") or parsed_ev.get("conversation_id") or ""
                    ).strip()
                    if cid:
                        conversation_id = cid
                    ev_usage = extract_claude_usage(parsed_ev)
                    if ev_usage.total_tokens > 0 or ev_usage.estimated_cost_usd > 0:
                        usage = ev_usage
                    if (
                        str(parsed_ev.get("type") or "").strip().lower() == "result"
                        or any(
                            k in parsed_ev
                            for k in ("structured_output", "result", "response", "payload")
                        )
                        or (
                            request.required_keys
                            and all(k in parsed_ev for k in request.required_keys)
                        )
                    ):
                        final_envelope = parsed_ev
                    for summary in _summarize_claude_stream_event(parsed_ev):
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
            raise FrontierProviderError("Frontier refinement stage canceled by user.")
        if timeout_val is not None and duration >= timeout_val and proc.returncode != 0:
            raise FrontierProviderError(
                f"Claude Code frontier turn timed out after {request.timeout_seconds}s."
            )
        if final_envelope is not None:
            env_err = claude_envelope_error(final_envelope)
            if env_err:
                raise FrontierProviderError(
                    f"Claude Code CLI returned error (exit {proc.returncode}): {env_err}"
                )
        if proc.returncode != 0 and not stdout.strip():
            raise FrontierProviderError(
                f"Claude Code CLI exited with code {proc.returncode}: {stderr.strip()[:600]}"
            )

        payload_obj: dict[str, Any] | None = None
        if final_envelope is not None:
            with contextlib.suppress(FrontierProviderError):
                payload_obj = extract_json_object_from_payload(
                    final_envelope,
                    required_keys=request.required_keys,
                )

        if payload_obj is None:
            whole: dict[str, Any] | None = None
            try:
                loaded_whole = json.loads(stdout.strip())
                if isinstance(loaded_whole, dict):
                    whole = loaded_whole
            except json.JSONDecodeError:
                whole = None

            if whole is not None:
                env_err = claude_envelope_error(whole)
                if env_err:
                    raise FrontierProviderError(
                        f"Claude Code CLI returned error (exit {proc.returncode}): {env_err}"
                    )
                cid = str(
                    whole.get("session_id") or whole.get("conversation_id") or ""
                ).strip()
                if cid:
                    conversation_id = cid
                whole_usage = extract_claude_usage(whole)
                if whole_usage.total_tokens > 0 or whole_usage.estimated_cost_usd > 0:
                    usage = whole_usage
                with contextlib.suppress(FrontierProviderError):
                    payload_obj = extract_json_object_from_payload(
                        whole,
                        required_keys=request.required_keys,
                    )

        if payload_obj is None:
            payload_obj = extract_json_object_from_text(
                stdout or stderr,
                required_keys=request.required_keys,
            )

        return FrontierTurnResult(
            provider=self.name,
            model=model,
            effort=effort,
            payload=payload_obj,
            raw_text=stdout,
            conversation_id=conversation_id,
            usage=usage,
            duration_seconds=duration,
            command=sanitize_claude_command(cmd),
            raw_stdout=stdout,
            raw_stderr=stderr,
            skill_used=request.skill_name,
            events=collected_events,
        )
