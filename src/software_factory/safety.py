"""Worktree-scoped shell safety guardrails, path containment, and budget enforcement."""

from __future__ import annotations

import re
from pathlib import Path

from software_factory.config import GuardrailsConfig
from software_factory.models import TokenUsage


class SafetyViolationError(RuntimeError):
    """Raised when an agent attempts a disallowed file path or shell command."""


class BudgetExceededError(RuntimeError):
    """Raised when an issue run exceeds its configured token or USD cost ceiling."""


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


class CostBudgetTracker:
    """Tracks cumulative token and USD spend for an issue run and enforces hard caps."""

    def __init__(self, guardrails: GuardrailsConfig) -> None:
        self.guardrails = guardrails
        self.usage = TokenUsage()

    def record(self, delta: TokenUsage) -> None:
        self.usage = self.usage.add(delta)
        self.check()

    def check(self) -> None:
        if self.usage.uncached_tokens > self.guardrails.max_tokens_per_issue:
            raise BudgetExceededError(
                f"Token cap exceeded: {self.usage.uncached_tokens} uncached tokens "
                f"({self.usage.total_tokens} total) > {self.guardrails.max_tokens_per_issue}"
            )
        if self.usage.estimated_cost_usd > self.guardrails.max_cost_usd_per_issue:
            raise BudgetExceededError(
                f"Cost cap exceeded: ${self.usage.estimated_cost_usd:.4f} > "
                f"${self.guardrails.max_cost_usd_per_issue:.2f}"
            )
