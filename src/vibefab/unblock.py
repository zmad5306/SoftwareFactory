"""Optional stronger-model / CLI fallback unblock runner for stalled Build cycles."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vibefab.config import FallbackConfig, TargetRepoConfig
from vibefab.models import (
    ArchitectOutput,
    GitHubIssue,
    ProductOwnerOutput,
    TokenUsage,
)
from vibefab.uat.antigravity import (
    ANTIGRAVITY_EFFORT_ALIASES,
    ANTIGRAVITY_MODEL_ALIASES,
    _extract_usage,
)

_EFFORT_SUFFIXES = ("-low", "-medium", "-high", "-xhigh", "-max")


class FallbackUnblockError(RuntimeError):
    """Raised when the fallback unblock provider fails to execute."""


@dataclass
class FallbackUnblockResult:
    """Result returned by a fallback unblock attempt."""

    provider: str
    model: str
    effort: str
    summary: str
    usage: TokenUsage = field(default_factory=TokenUsage)
    duration_seconds: float = 0.0
    command: list[str] = field(default_factory=list)
    raw_stdout: str = ""
    raw_stderr: str = ""


def _normalize_agy_model(model: str | None, default_model: str) -> str:
    cleaned = (model or "").strip()
    if not cleaned:
        return default_model
    return ANTIGRAVITY_MODEL_ALIASES.get(cleaned.lower(), cleaned)


def _normalize_agy_effort(effort: str | None, default_effort: str) -> str:
    cleaned = (effort or "").strip().lower()
    if not cleaned:
        return default_effort
    return ANTIGRAVITY_EFFORT_ALIASES.get(cleaned, cleaned)


def build_unblock_prompt(
    *,
    issue: GitHubIssue,
    po_output: ProductOwnerOutput | None,
    architect_output: ArchitectOutput | None,
    target_config: TargetRepoConfig,
    stall_reason: str,
    rework_feedback: str,
    repo_instructions: str = "",
    parent_story_context: str = "",
) -> str:
    """Construct a focused unblock prompt for a stronger CLI agent inside the live worktree."""
    sections: list[str] = [
        "You are acting as a senior unblock engineer inside an existing git worktree where an "
        "autonomous local model stalled while implementing the GitHub issue below.",
        "Your job is to inspect the existing work-in-progress edits in this worktree, diagnose "
        "and fix the root cause of the blocking failure(s), verify every check passes, and leave "
        "the repository in a clean, passing state ready for Test & Review.",
        "",
        f"## Issue #{issue.number}: {issue.title}",
        issue.body.strip() or "(no issue body)",
    ]
    if po_output is not None and po_output.acceptance_criteria:
        sections.append("\n## Acceptance Criteria")
        sections.extend(f"- {ac}" for ac in po_output.acceptance_criteria)
    if architect_output is not None:
        sections.append("\n## Implementation Plan")
        if architect_output.plan_summary:
            sections.append(architect_output.plan_summary)
        if architect_output.files_to_modify:
            sections.append("Planned files: " + ", ".join(architect_output.files_to_modify))
    if repo_instructions.strip():
        sections.append("\n## Repository Instructions\n" + repo_instructions.strip()[:3000])
    if parent_story_context.strip():
        sections.append("\n" + parent_story_context.strip())

    sections.append("\n## Why Local Build Stalled")
    sections.append(stall_reason.strip() or "Repeated Build verification failures.")
    if rework_feedback.strip():
        sections.append("\n## Latest Verification / Review Feedback")
        sections.append(rework_feedback.strip()[:6000])

    verify_steps = target_config.commands.ordered_verification_steps()
    if verify_steps:
        sections.append("\n## Required Verification Commands (Must All Exit 0)")
        sections.extend(f"- `{name}`: `{cmd}`" for name, cmd in verify_steps)

    sections.append(
        "\n## Rules\n"
        "1. Preserve good existing WIP in the worktree; fix the root cause rather than deleting "
        "required functionality or weakening tests.\n"
        "2. Run all required verification commands above (and any AC scripts) until every single "
        "one exits 0 cleanly. Do NOT leave stray scratch files behind.\n"
        "3. Do NOT run `git push`, `git checkout -- .`, or modify files outside this worktree.\n"
        "4. When finished, output a concise plain-text summary of the root cause and fix."
    )
    return "\n".join(sections)


def _run_antigravity_unblock(
    *,
    config: FallbackConfig,
    options: dict[str, Any],
    prompt: str,
    worktree_path: Path,
) -> FallbackUnblockResult:
    binary = str(options.get("binary") or "agy")
    if not shutil.which(binary):
        raise FallbackUnblockError(
            f"Antigravity CLI binary '{binary}' not found on PATH for fallback unblock."
        )

    model = _normalize_agy_model(config.model, "gemini-4-neon")
    effort = _normalize_agy_effort(config.effort, "high")

    cmd: list[str] = [
        binary,
        "-p",
        prompt,
        "--output-format",
        "json",
    ]
    if model:
        cmd.extend(["--model", model])
    model_lower = model.lower()
    has_embedded_effort = any(model_lower.endswith(sfx) for sfx in _EFFORT_SUFFIXES)
    if effort and "orchestrator" not in model_lower and not has_embedded_effort:
        cmd.extend(["--effort", effort])

    mode = options.get("mode", "auto")
    if mode is not None and str(mode).strip():
        cmd.extend(["--mode", str(mode).strip()])
    if bool(options.get("sandbox", False)):
        cmd.append("--sandbox")
    if bool(options.get("dangerously_skip_permissions", False)):
        cmd.append("--dangerously-skip-permissions")
    if config.timeout_seconds > 0:
        cmd.extend(["--print-timeout", f"{int(config.timeout_seconds)}s"])
    extra_args = options.get("extra_args")
    if isinstance(extra_args, list):
        cmd.extend(str(a) for a in extra_args if str(a).strip())

    env = os.environ.copy()
    env_overrides = options.get("env")
    if isinstance(env_overrides, dict):
        for k, v in env_overrides.items():
            env[str(k)] = str(v)

    timeout_val = int(config.timeout_seconds) + 30 if config.timeout_seconds > 0 else None
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_val,
            env=env,
        )
    except FileNotFoundError as exc:
        raise FallbackUnblockError(f"Antigravity CLI '{binary}' not found: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise FallbackUnblockError(
            f"Antigravity fallback unblock timed out after {config.timeout_seconds}s."
        ) from exc

    duration = round(time.monotonic() - started, 3)
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    usage = TokenUsage()
    summary = ""

    stripped = stdout.strip()
    if stripped:
        try:
            envelope = json.loads(stripped)
            if isinstance(envelope, dict):
                status = str(envelope.get("status") or "").strip().upper()
                err_msg = str(envelope.get("error") or "").strip()
                if (
                    proc.returncode != 0
                    or err_msg
                    or status in {"ERROR", "FAILED", "CANCELLED", "TIMEOUT"}
                ):
                    detail = err_msg or stderr.strip() or f"status={status or 'unknown'}"
                    raise FallbackUnblockError(
                        f"Antigravity CLI exited with code {proc.returncode}: {detail}"
                    )
                usage = _extract_usage(envelope)
                summary = str(envelope.get("response") or envelope.get("result") or "").strip()
        except json.JSONDecodeError:
            pass

    if proc.returncode != 0 and not summary:
        detail = stderr.strip() or stripped[-400:] or f"exit code {proc.returncode}"
        raise FallbackUnblockError(f"Antigravity fallback unblock failed: {detail}")

    return FallbackUnblockResult(
        provider="antigravity",
        model=model,
        effort=effort,
        summary=(summary or "Fallback unblock completed.")[:2000],
        usage=usage,
        duration_seconds=duration,
        command=[cmd[0], "-p", "<prompt>", *cmd[3:]],
        raw_stdout=stdout,
        raw_stderr=stderr,
    )


def _run_command_unblock(
    *,
    config: FallbackConfig,
    options: dict[str, Any],
    prompt: str,
    worktree_path: Path,
) -> FallbackUnblockResult:
    raw_cmd = options.get("command")
    if not isinstance(raw_cmd, list) or not raw_cmd:
        raise FallbackUnblockError(
            "Custom command fallback provider requires a non-empty `command` list in "
            "`fallback.providers.command.command`."
        )
    placeholders = {
        "prompt": prompt,
        "model": config.model,
        "effort": config.effort,
        "worktree": str(worktree_path),
    }
    cmd = [str(part).format(**placeholders) for part in raw_cmd]
    env = os.environ.copy()
    env_overrides = options.get("env")
    if isinstance(env_overrides, dict):
        for k, v in env_overrides.items():
            env[str(k)] = str(v)

    timeout_val = int(config.timeout_seconds) if config.timeout_seconds > 0 else None
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_val,
            env=env,
        )
    except FileNotFoundError as exc:
        raise FallbackUnblockError(f"Fallback command executable not found: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise FallbackUnblockError(
            f"Custom fallback unblock timed out after {config.timeout_seconds}s."
        ) from exc

    duration = round(time.monotonic() - started, 3)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise FallbackUnblockError(
            f"Custom fallback command exited with code {proc.returncode}: {detail}"
        )
    return FallbackUnblockResult(
        provider="command",
        model=config.model,
        effort=config.effort,
        summary=(proc.stdout or "Custom fallback unblock completed.").strip()[:2000],
        duration_seconds=duration,
        command=[str(p) for p in raw_cmd],
        raw_stdout=proc.stdout or "",
        raw_stderr=proc.stderr or "",
    )


def _run_claude_unblock(
    *,
    config: FallbackConfig,
    options: dict[str, Any],
    prompt: str,
    worktree_path: Path,
) -> FallbackUnblockResult:
    from vibefab.frontier.claude import (
        build_claude_cli_command,
        claude_envelope_error,
        extract_claude_usage,
        normalize_claude_effort,
        normalize_claude_model,
        sanitize_claude_command,
    )

    binary = str(options.get("binary") or "claude")
    if not shutil.which(binary):
        raise FallbackUnblockError(
            f"Claude Code CLI binary '{binary}' not found on PATH for fallback unblock."
        )

    model = normalize_claude_model(config.model)
    effort = normalize_claude_effort(config.effort)
    cmd = build_claude_cli_command(
        binary=binary,
        prompt=prompt,
        model=model,
        effort=effort,
        options=options,
        output_format="json",
        default_permission_mode="acceptEdits",
    )

    env = os.environ.copy()
    env_overrides = options.get("env")
    if isinstance(env_overrides, dict):
        for k, v in env_overrides.items():
            env[str(k)] = str(v)

    timeout_val = int(config.timeout_seconds) + 30 if config.timeout_seconds > 0 else None
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_val,
            env=env,
        )
    except FileNotFoundError as exc:
        raise FallbackUnblockError(f"Claude Code CLI '{binary}' not found: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise FallbackUnblockError(
            f"Claude Code fallback unblock timed out after {config.timeout_seconds}s."
        ) from exc

    duration = round(time.monotonic() - started, 3)
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    usage = TokenUsage()
    summary = ""

    stripped = stdout.strip()
    if stripped:
        try:
            envelope = json.loads(stripped)
            if isinstance(envelope, dict):
                env_err = claude_envelope_error(envelope)
                if proc.returncode != 0 or env_err:
                    detail = env_err or stderr.strip() or f"exit code {proc.returncode}"
                    raise FallbackUnblockError(
                        f"Claude Code CLI exited with code {proc.returncode}: {detail}"
                    )
                usage = extract_claude_usage(envelope)
                summary = str(envelope.get("result") or envelope.get("response") or "").strip()
        except json.JSONDecodeError:
            pass

    if proc.returncode != 0 and not summary:
        detail = stderr.strip() or stripped[-400:] or f"exit code {proc.returncode}"
        raise FallbackUnblockError(f"Claude Code fallback unblock failed: {detail}")

    return FallbackUnblockResult(
        provider="claude",
        model=model,
        effort=effort,
        summary=(summary or "Fallback unblock completed.")[:2000],
        usage=usage,
        duration_seconds=duration,
        command=sanitize_claude_command(cmd),
        raw_stdout=stdout,
        raw_stderr=stderr,
    )


def _run_codex_unblock(
    *,
    config: FallbackConfig,
    options: dict[str, Any],
    prompt: str,
    worktree_path: Path,
) -> FallbackUnblockResult:
    import contextlib
    import tempfile

    from vibefab.frontier.codex import (
        build_codex_cli_command,
        normalize_codex_effort,
        normalize_codex_model,
        parse_codex_jsonl_output,
        read_last_message_file,
    )

    binary = str(options.get("binary") or "codex")
    if not shutil.which(binary):
        raise FallbackUnblockError(
            f"Codex CLI binary '{binary}' not found on PATH for fallback unblock."
        )

    model = normalize_codex_model(config.model)
    effort = normalize_codex_effort(config.effort)

    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".txt",
        prefix="sf_codex_unblock_last_",
        delete=False,
        encoding="utf-8",
    ) as lf:
        last_msg_path = Path(lf.name)

    try:
        cmd = build_codex_cli_command(
            binary=binary,
            model=model,
            effort=effort,
            options=options,
            json_events=True,
            output_last_message_path=last_msg_path,
            default_sandbox="workspace-write",
        )

        env = os.environ.copy()
        env_overrides = options.get("env")
        if isinstance(env_overrides, dict):
            for k, v in env_overrides.items():
                env[str(k)] = str(v)

        timeout_val = int(config.timeout_seconds) + 30 if config.timeout_seconds > 0 else None
        started = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(worktree_path),
                input=prompt,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_val,
                env=env,
            )
        except FileNotFoundError as exc:
            raise FallbackUnblockError(f"Codex CLI '{binary}' not found: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise FallbackUnblockError(
                f"Codex fallback unblock timed out after {config.timeout_seconds}s."
            ) from exc

        duration = round(time.monotonic() - started, 3)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        state = parse_codex_jsonl_output(stdout)
        last_msg = read_last_message_file(last_msg_path)
        summary = (last_msg or state.last_agent_message).strip()

        if proc.returncode != 0 and state.error_message:
            raise FallbackUnblockError(
                f"Codex CLI exited with code {proc.returncode}: {state.error_message}"
            )
        if proc.returncode != 0 and not summary:
            detail = stderr.strip() or stdout.strip()[-400:] or f"exit code {proc.returncode}"
            raise FallbackUnblockError(f"Codex fallback unblock failed: {detail}")

        return FallbackUnblockResult(
            provider="codex",
            model=model,
            effort=effort,
            summary=(summary or "Fallback unblock completed.")[:2000],
            usage=state.usage,
            duration_seconds=duration,
            command=cmd,
            raw_stdout=stdout,
            raw_stderr=stderr,
        )
    finally:
        with contextlib.suppress(OSError):
            last_msg_path.unlink(missing_ok=True)


def run_fallback_cli(
    *,
    config: FallbackConfig,
    prompt: str,
    worktree_path: Path,
    event_type: str = "fallback_unblock_started",
    event_reason: str = "",
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> FallbackUnblockResult:
    """Execute a configured Frontier CLI provider inside `worktree_path` with `prompt`."""
    from vibefab.config import canonical_provider_name

    raw_provider = config.provider.strip().lower()
    provider = canonical_provider_name(raw_provider)
    options = config.provider_options(raw_provider)

    if on_event is not None:
        on_event(
            {
                "type": event_type,
                "provider": provider,
                "model": config.model,
                "effort": config.effort,
                "reason": event_reason[:300],
            }
        )

    if provider == "mock":
        callback = options.get("callback")
        if callable(callback):
            callback(worktree_path, prompt)
        if bool(options.get("fail", False)):
            raise FallbackUnblockError(str(options.get("error") or "Mock fallback provider error"))
        return FallbackUnblockResult(
            provider="mock",
            model=config.model or "mock-unblock",
            effort=config.effort or "high",
            summary=str(options.get("summary") or "Mock fallback unblock applied fix."),
            usage=TokenUsage(prompt_tokens=100, completion_tokens=50),
            duration_seconds=0.01,
        )

    if provider == "antigravity":
        return _run_antigravity_unblock(
            config=config,
            options=options,
            prompt=prompt,
            worktree_path=worktree_path,
        )

    if provider == "claude":
        return _run_claude_unblock(
            config=config,
            options=options,
            prompt=prompt,
            worktree_path=worktree_path,
        )

    if provider == "codex":
        return _run_codex_unblock(
            config=config,
            options=options,
            prompt=prompt,
            worktree_path=worktree_path,
        )

    if provider == "command":
        return _run_command_unblock(
            config=config,
            options=options,
            prompt=prompt,
            worktree_path=worktree_path,
        )

    raise FallbackUnblockError(
        f"Unknown fallback unblock provider '{config.provider}'. "
        "Supported providers: antigravity, claude, codex, command, mock."
    )


def run_fallback_unblock(
    *,
    config: FallbackConfig,
    issue: GitHubIssue,
    po_output: ProductOwnerOutput | None,
    architect_output: ArchitectOutput | None,
    target_config: TargetRepoConfig,
    worktree_path: Path,
    stall_reason: str,
    rework_feedback: str,
    repo_instructions: str = "",
    parent_story_context: str = "",
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> FallbackUnblockResult:
    """Execute one stronger-model/CLI unblock pass inside the live worktree."""
    prompt = build_unblock_prompt(
        issue=issue,
        po_output=po_output,
        architect_output=architect_output,
        target_config=target_config,
        stall_reason=stall_reason,
        rework_feedback=rework_feedback,
        repo_instructions=repo_instructions,
        parent_story_context=parent_story_context,
    )
    return run_fallback_cli(
        config=config,
        prompt=prompt,
        worktree_path=worktree_path,
        event_type="fallback_unblock_started",
        event_reason=stall_reason,
        on_event=on_event,
    )
