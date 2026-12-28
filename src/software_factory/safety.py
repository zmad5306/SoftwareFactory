"""Worktree-scoped shell safety guardrails, path containment, and budget enforcement."""

from __future__ import annotations

import hashlib
import re
import shlex
import shutil
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from software_factory.config import GuardrailsConfig, TargetRepoCommands
from software_factory.models import CommandEvidence, TokenUsage


class SafetyViolationError(RuntimeError):
    """Raised when an agent attempts a disallowed file path or shell command."""


class BudgetExceededError(RuntimeError):
    """Raised when an issue run exceeds its configured token or USD cost ceiling."""


class EnvironmentToolchainError(RuntimeError):
    """Raised when a required verification toolchain binary is missing from the host environment."""


_SHELL_OPERATORS = {"&&", "||", ";", "|", "&"}
_SHELL_PREFIX_WRAPPERS = {"!", "env", "time", "nice", "command", "nohup", "exec"}
_SHELL_BUILTINS = {
    "cd",
    "export",
    "set",
    "unset",
    "true",
    "false",
    "test",
    "[",
    "[[",
    "if",
    "then",
    "elif",
    "else",
    "fi",
    "for",
    "while",
    "until",
    "do",
    "done",
    "case",
    "esac",
    "echo",
    "printf",
    "exit",
    "return",
    "source",
    ".",
    ":",
    "pwd",
    "shift",
    "eval",
    "local",
    "readonly",
    "trap",
    "umask",
    "wait",
    "kill",
    "read",
    "type",
    "hash",
    "ulimit",
    "alias",
    "unalias",
    "builtin",
    "declare",
    "typeset",
}


def extract_leading_executables(command: str) -> list[str]:
    """Extract bare executable names from a shell verification command."""
    stripped = command.strip()
    if not stripped:
        return []
    try:
        lexer = shlex.shlex(stripped, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return []

    executables: list[str] = []
    seen: set[str] = set()
    expect_cmd = True

    for tok in tokens:
        if tok in _SHELL_OPERATORS:
            expect_cmd = True
            continue
        if not expect_cmd:
            continue

        # Skip leading environment variable assignments like RUST_BACKTRACE=1
        if "=" in tok and not tok.startswith("="):
            var_name = tok.split("=", 1)[0]
            if var_name.isidentifier():
                continue

        if tok in _SHELL_PREFIX_WRAPPERS:
            continue

        expect_cmd = False
        if (
            tok in _SHELL_BUILTINS
            or "/" in tok
            or tok.startswith(("$", "(", ")", "{", "}", "-"))
        ):
            continue
        if tok not in seen:
            seen.add(tok)
            executables.append(tok)

    return executables


def is_missing_command_evidence(evidence: CommandEvidence) -> bool:
    """Return True when a verification command failed with POSIX exit 127 (command not found)."""
    return evidence.exit_code == 127


def check_toolchain_preflight(
    commands: TargetRepoCommands,
    env_path: str | None = None,
) -> list[str]:
    """Verify required toolchain binaries exist on PATH before spending Developer tokens."""
    steps: list[tuple[str, str]]
    if commands.install.strip():
        # When an install command is configured, only preflight the installer itself
        # because downstream tools (pytest, ruff, etc.) may be installed by it.
        steps = [("install", commands.install.strip())]
    else:
        steps = commands.ordered_verification_steps()

    missing: list[str] = []
    seen_missing: set[str] = set()
    for step_name, cmd in steps:
        for exe in extract_leading_executables(cmd):
            if exe in seen_missing:
                continue
            if shutil.which(exe, path=env_path) is None:
                seen_missing.add(exe)
                missing.append(f"`{exe}` (required by `{step_name}`: `{cmd}`)")
    return missing


_BLOCKED_COMMAND_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsudo\b"), "privilege escalation (`sudo`) is not allowed"),
    (
        re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(/|~|\$HOME|\.\.)"),
        "destructive recursive delete outside worktree",
    ),
    (
        re.compile(r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+(/|~|\$HOME|\.\.)"),
        "destructive recursive delete outside worktree",
    ),
    (
        re.compile(r"\b(mkfs|dd\s+if=|shutdown|reboot|halt|poweroff)\b"),
        "destructive system command",
    ),
    (
        re.compile(r"\bgit\s+push\b.*(--force|\s-f\b|\+HEAD|\bmain\b|\bmaster\b)"),
        "force-pushing or pushing directly to main/master is forbidden",
    ),
    (
        re.compile(r"\bgit\s+reset\s+--hard\b"),
        "hard-resetting the worktree is forbidden (would discard uncommitted edits)",
    ),
    (
        re.compile(r"\bgit\s+(?:checkout\s+(?:--\s+)?\.|restore\s+(?:--\s+)?\.)(?:\s|$|[;&|])"),
        "wholesale worktree revert (`git checkout -- .` / `git restore .`) is forbidden",
    ),
    (
        re.compile(r"\b(printenv|env\b|set\b)\s*$"),
        "dumping process environment variables is not allowed",
    ),
    (
        re.compile(r"(LOCAL_AI_API_KEY|LLM_API_KEY|GITHUB_TOKEN|GH_TOKEN|OPENAI_API_KEY)"),
        "referencing secret environment variables in shell commands is forbidden",
    ),
    (re.compile(r"curl\s+.*\|\s*(ba)?sh"), "piping remote scripts to shell is forbidden"),
    (re.compile(r"wget\s+.*\|\s*(ba)?sh"), "piping remote scripts to shell is forbidden"),
    (re.compile(r":\(\)\s*\{"), "fork bomb pattern detected"),
]


def resolve_safe_path(worktree_root: Path, raw_path: str) -> Path:
    """Resolve a path and ensure it remains strictly inside `worktree_root`."""
    if not raw_path or not raw_path.strip():
        raise SafetyViolationError("Path must not be empty")

    root_resolved = worktree_root.resolve()
    candidate = Path(raw_path)
    target = (
        candidate.resolve() if candidate.is_absolute() else (root_resolved / candidate).resolve()
    )

    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise SafetyViolationError(
            f"Path '{raw_path}' escapes worktree root '{root_resolved}'"
        ) from exc

    return target


def validate_shell_command(command: str, worktree_root: Path) -> None:
    """Validate a shell command against worktree-scoped safety policies."""
    stripped = command.strip()
    if not stripped:
        raise SafetyViolationError("Command must not be empty")

    for pattern, reason in _BLOCKED_COMMAND_PATTERNS:
        if pattern.search(stripped):
            raise SafetyViolationError(f"Blocked shell command ({reason}): {stripped}")

    # Prevent changing directory outside the worktree via explicit `cd /...` or `cd ..`
    cd_matches = re.findall(r"(?:^|[;&|]\s*)cd\s+([^\s;&|]+)", stripped)
    root_resolved = worktree_root.resolve()
    for target_dir in cd_matches:
        cleaned = target_dir.strip("'\"")
        if cleaned.startswith("~") or cleaned == "-":
            raise SafetyViolationError(f"Blocked `cd` target outside worktree: {cleaned}")
        resolved = (
            Path(cleaned).resolve()
            if Path(cleaned).is_absolute()
            else (root_resolved / cleaned).resolve()
        )
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise SafetyViolationError(f"Blocked `cd` escaping worktree root: {cleaned}") from exc


_VOLATILE_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_VOLATILE_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds)\b", re.IGNORECASE)
_VOLATILE_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_VOLATILE_WS_RE = re.compile(r"\s+")


def _normalize_diagnostic_text(text: str) -> str:
    """Strip volatile addresses, timestamps, durations, and extra whitespace for comparison."""
    cleaned = _VOLATILE_TIMESTAMP_RE.sub("<ts>", text)
    cleaned = _VOLATILE_HEX_RE.sub("<hex>", cleaned)
    cleaned = _VOLATILE_DURATION_RE.sub("<dur>", cleaned)
    cleaned = _VOLATILE_WS_RE.sub(" ", cleaned).strip().lower()
    return cleaned[:2000]


def compute_failure_fingerprint(
    gate: str,
    failures: Sequence[str],
    detail: str = "",
) -> str:
    """Compute a stable short digest for a gate failure to detect stagnation vs forward progress."""
    parts = [gate.strip().lower()]
    parts.extend(_normalize_diagnostic_text(f) for f in failures if f.strip())
    if detail.strip():
        parts.append(_normalize_diagnostic_text(detail))
    payload = "\n".join(parts).encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()[:16]


def compute_diff_fingerprint(diff_text: str) -> str:
    """Compute a stable short digest of the current worktree diff."""
    normalized = diff_text.strip().encode("utf-8", errors="replace")
    return hashlib.sha256(normalized).hexdigest()[:16]


class CostBudgetTracker:
    """Tracks cumulative token, USD spend, and wall-clock elapsed time for an issue run."""

    def __init__(
        self,
        guardrails: GuardrailsConfig,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.guardrails = guardrails
        self.usage = TokenUsage()
        self._clock = clock
        self._started_at = self._clock()

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, self._clock() - self._started_at)

    def record(self, delta: TokenUsage) -> None:
        self.usage = self.usage.add(delta)
        self.check()

    def check(self) -> None:
        max_wall = self.guardrails.max_wall_time_seconds
        if max_wall > 0 and self.elapsed_seconds > max_wall:
            raise BudgetExceededError(
                f"Wall-clock time cap exceeded: {int(self.elapsed_seconds)}s > {max_wall}s"
            )
        if (
            self.guardrails.max_tokens_per_issue > 0
            and self.usage.uncached_tokens > self.guardrails.max_tokens_per_issue
        ):
            raise BudgetExceededError(
                f"Token cap exceeded: {self.usage.uncached_tokens} uncached tokens "
                f"({self.usage.total_tokens} total) > {self.guardrails.max_tokens_per_issue}"
            )
        if (
            self.guardrails.max_cost_usd_per_issue > 0
            and self.usage.estimated_cost_usd > self.guardrails.max_cost_usd_per_issue
        ):
            raise BudgetExceededError(
                f"Cost cap exceeded: ${self.usage.estimated_cost_usd:.4f} > "
                f"${self.guardrails.max_cost_usd_per_issue:.2f}"
            )
