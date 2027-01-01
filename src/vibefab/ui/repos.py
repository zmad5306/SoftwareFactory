"""Multi-repository discovery (local `repos_dir` scanner + GitHub API) and persisted UI settings."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from vibefab.github_auth import (
    GitHubAuthProvider,
    TokenAuthProvider,
)

_GITHUB_REMOTE_PATTERNS = [
    re.compile(r"^https?://(?:[^/@]+@)?github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", re.IGNORECASE),
    re.compile(r"^git@github\.com:([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", re.IGNORECASE),
    re.compile(r"^ssh://git@github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", re.IGNORECASE),
]
_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def validate_repo_full_name(full_name: str) -> str:
    cleaned = full_name.strip().strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    if not _OWNER_REPO_RE.match(cleaned):
        raise ValueError(f"Expected 'owner/repo' format, got: '{full_name}'")
    return cleaned


def parse_github_remote_url(url: str) -> str | None:
    """Extract canonical `owner/repo` from a GitHub HTTPS or SSH remote URL."""
    cleaned = url.strip()
    for pattern in _GITHUB_REMOTE_PATTERNS:
        match = pattern.match(cleaned)
        if match:
            owner, repo = match.group(1), match.group(2)
            return f"{owner}/{repo}"
    return None


def _run_git_read(args: list[str], cwd: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (FileNotFoundError, subprocess.SubprocessError):
        pass
    return ""


def _detect_default_branch(repo_path: Path) -> str:
    head_ref = _run_git_read(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], repo_path)
    if head_ref.startswith("origin/"):
        return head_ref[len("origin/") :]
    sym = _run_git_read(["symbolic-ref", "--short", "HEAD"], repo_path)
    if sym:
        return sym
    current = _run_git_read(["rev-parse", "--abbrev-ref", "HEAD"], repo_path)
    if current and current != "HEAD":
        return current
    return "main"


def _inspect_git_checkout(repo_path: Path) -> dict[str, Any] | None:
    remote_url = _run_git_read(["config", "--get", "remote.origin.url"], repo_path)
    full_name = parse_github_remote_url(remote_url) if remote_url else None
    if not full_name:
        return None
    repo_config_file = next(
        (
            name
            for name in (".vibefab.yml", ".vibefab.yaml", ".factory.yml", ".factory.yaml")
            if (repo_path / name).is_file()
        ),
        None,
    )
    return {
        "full_name": full_name,
        "default_branch": _detect_default_branch(repo_path),
        "source": "local",
        "local_path": str(repo_path),
        "has_factory_yml": repo_config_file is not None,
        "repo_config_file": repo_config_file,
        "has_agents_md": (repo_path / "AGENTS.md").is_file()
        or (repo_path / "CLAUDE.md").is_file(),
        "has_uat_skill": any(
            (repo_path / rel).is_file()
            for rel in (
                ".agents/skills/vibefab-merge/SKILL.md",
                ".vibefab/skills/merge/SKILL.md",
                ".agents/skills/vibefab-uat/SKILL.md",
                ".vibefab/skills/uat/SKILL.md",
                ".agents/skills/factory-merge/SKILL.md",
                ".agents/skills/merge-review/SKILL.md",
                ".agents/skills/merge/SKILL.md",
                ".factory/skills/merge/SKILL.md",
                ".agents/skills/factory-uat/SKILL.md",
                ".agents/skills/uat-review/SKILL.md",
                ".agents/skills/uat/SKILL.md",
                ".factory/skills/uat/SKILL.md",
            )
        ),
    }


def scan_local_repos(repos_dir: Path, max_depth: int = 2) -> list[dict[str, Any]]:
    """Scan a root directory (1–2 levels deep) for git repositories with GitHub origin remotes."""
    root = repos_dir.expanduser().resolve()
    if not root.is_dir():
        return []

    found: dict[str, dict[str, Any]] = {}

    def _walk(current: Path, depth: int) -> None:
        if (current / ".git").exists():
            info = _inspect_git_checkout(current)
            if info is not None and info["full_name"].lower() not in found:
                found[info["full_name"].lower()] = info
            return
        if depth >= max_depth:
            return
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith(".") or entry.name in {"node_modules", "__pycache__", "venv"}:
                continue
            if entry.is_dir():
                _walk(entry, depth + 1)

    _walk(root, 0)
    return sorted(found.values(), key=lambda item: item["full_name"].lower())


def fetch_github_user_repos(
    token: str | None = None,
    api_base: str = "https://api.github.com",
    limit: int = 100,
    auth: GitHubAuthProvider | None = None,
) -> list[dict[str, Any]]:
    """List repositories accessible via the active GitHub App installations or token fallback."""
    if auth is not None:
        return auth.list_accessible_repos(limit=limit)
    provider = TokenAuthProvider(token=token, api_base=api_base)
    return provider.list_accessible_repos(limit=limit)


class UISettingsStore:
    """Persists UI-level repo selection, `repos_dir`, and saved custom repos inside `state_dir`."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {
                "repos_dir": None,
                "active_repo": None,
                "active_default_branch": None,
                "active_profile": None,
                "custom_repos": [],
                "notifications": None,
            }
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Settings file must be a JSON object")
        except (OSError, json.JSONDecodeError, ValueError):
            return {
                "repos_dir": None,
                "active_repo": None,
                "active_default_branch": None,
                "active_profile": None,
                "custom_repos": [],
                "notifications": None,
            }
        return {
            "repos_dir": data.get("repos_dir"),
            "active_repo": data.get("active_repo"),
            "active_default_branch": data.get("active_default_branch"),
            "active_profile": data.get("active_profile"),
            "custom_repos": list(data.get("custom_repos") or []),
            "notifications": data.get("notifications")
            if isinstance(data.get("notifications"), dict)
            else None,
            "factory_health_dismissals": data.get("factory_health_dismissals")
            if isinstance(data.get("factory_health_dismissals"), dict)
            else {},
        }

    def save(self, settings: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        tmp.replace(self.path)
