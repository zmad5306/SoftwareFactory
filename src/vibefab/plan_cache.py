"""Persistent, content-addressed Plan cache so retries never re-burn Frontier Plan tokens."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from vibefab.config import TargetRepoConfig
from vibefab.github_client import STATUS_COMMENT_MARKERS
from vibefab.models import (
    ArchitectOutput,
    GitHubIssue,
    IssueComment,
    MergeConflictInfo,
    PullRequestInfo,
)

if TYPE_CHECKING:
    from vibefab.skills import ResolvedPhaseSkill

logger = logging.getLogger(__name__)

_PLAN_CACHE_VERSION = 1
_NON_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


class CachedPlanArtifact(BaseModel):
    """Persisted `ArchitectOutput` keyed by a deterministic input fingerprint."""

    version: int = _PLAN_CACHE_VERSION
    target_repo: str
    issue_number: int
    fingerprint: str
    source_run_id: str
    source_model: str
    source_route: str
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    architect_output: ArchitectOutput


def _repo_slug(target_repo: str) -> str:
    cleaned = _NON_SLUG_RE.sub("_", (target_repo or "default").strip()).strip("_")
    return cleaned or "default"


def _is_status_comment(body: str) -> bool:
    text = body or ""
    return any(marker in text for marker in STATUS_COMMENT_MARKERS)


def _normalize_comments(comments: list[IssueComment]) -> list[dict[str, str]]:
    """Return canonical non-status comments so bot progress updates never bust the Plan cache."""
    normalized: list[dict[str, str]] = []
    for comment in comments:
        body = (comment.body or "").strip()
        if not body or _is_status_comment(body):
            continue
        normalized.append(
            {
                "author": (comment.author or "").strip(),
                "body": body,
            }
        )
    return normalized


def resolve_base_branch_sha(worktree_path: Path, base_branch: str) -> str:
    """Resolve the current base branch tip SHA so upstream merges to `main` invalidate cached plans."""
    if not worktree_path or not worktree_path.exists():
        return ""
    for ref in (f"origin/{base_branch}", base_branch):
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--verify", ref],
                cwd=str(worktree_path),
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except Exception:  # noqa: BLE001
            return ""
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return ""


def compute_plan_input_fingerprint(
    *,
    target_repo: str,
    issue: GitHubIssue,
    existing_pr: PullRequestInfo | None,
    conflict_info: MergeConflictInfo | None,
    is_rework: bool,
    base_branch_sha: str,
    target_config: TargetRepoConfig,
    repo_instructions_source: str = "",
    repo_instructions: str = "",
    phase_skill: ResolvedPhaseSkill | None = None,
) -> str:
    """Compute a deterministic SHA-256 fingerprint of all ground-truth inputs to `Plan`.

    Deliberately excludes VibeFab's own automated status comments (`<!-- vibefab-status -->`)
    and volatile local `wip: checkpoint` branch commits so retries/restarts/unblocks after a
    Build failure reuse the written Plan with 0 Frontier tokens, while ANY change to the issue,
    human/UAT/PR review comments, `main` base SHA, merge conflicts, or repo config invalidates
    the cache automatically.
    """
    pr_payload: dict[str, Any] | None = None
    if existing_pr is not None:
        pr_payload = {
            "number": existing_pr.number,
            "title": (existing_pr.title or "").strip(),
            "body": (existing_pr.body or "").strip(),
            "head_branch": existing_pr.head_branch,
            "base_branch": existing_pr.base_branch,
            "comments": _normalize_comments(existing_pr.comments),
        }

    conflict_files = (
        sorted(cf.path for cf in conflict_info.conflicting_files)
        if (conflict_info is not None and conflict_info.has_conflicts)
        else []
    )

    payload: dict[str, Any] = {
        "version": _PLAN_CACHE_VERSION,
        "target_repo": target_repo,
        "issue_number": issue.number,
        "issue_title": (issue.title or "").strip(),
        "issue_body": (issue.body or "").strip(),
        "is_rework": bool(is_rework),
        "issue_comments": _normalize_comments(issue.comments),
        "existing_pr": pr_payload,
        "conflict_files": conflict_files,
        "base_branch_sha": (base_branch_sha or "").strip(),
        "target_config": {
            "stack": target_config.stack,
            "commands": {
                k: v for k, v in target_config.commands.model_dump().items() if str(v).strip()
            },
            "protected_paths": sorted(target_config.protected_paths),
            "adversarial_security_paths": sorted(target_config.adversarial_security_paths),
            "conformance_suites": sorted(target_config.conformance_suites),
        },
        "repo_instructions_source": (repo_instructions_source or "").strip(),
        "repo_instructions_sha256": hashlib.sha256(
            (repo_instructions or "").encode("utf-8")
        ).hexdigest(),
        "phase_skill_sha256": (
            hashlib.sha256((phase_skill.instructions or "").encode("utf-8")).hexdigest()
            if phase_skill is not None
            else ""
        ),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def plan_cache_path(cache_dir: Path, target_repo: str, issue_number: int) -> Path:
    """Return the per-issue persisted Plan JSON path."""
    return cache_dir / _repo_slug(target_repo) / f"issue-{issue_number}.json"


def load_cached_plan(
    cache_dir: Path,
    *,
    target_repo: str,
    issue_number: int,
    expected_fingerprint: str,
) -> CachedPlanArtifact | None:
    """Load a persisted Plan artifact if it exists, is valid, and matches `expected_fingerprint`."""
    path = plan_cache_path(cache_dir, target_repo, issue_number)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        artifact = CachedPlanArtifact.model_validate(raw)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Ignoring unreadable cached plan at %s: %s", path, exc)
        return None

    if artifact.version != _PLAN_CACHE_VERSION:
        return None
    if artifact.fingerprint != expected_fingerprint:
        return None
    if artifact.architect_output.decision != "proceed":
        return None
    return artifact


def save_cached_plan(
    cache_dir: Path,
    *,
    target_repo: str,
    issue_number: int,
    fingerprint: str,
    source_run_id: str,
    source_model: str,
    source_route: str,
    architect_output: ArchitectOutput,
) -> Path:
    """Atomically write a validated `ArchitectOutput` Plan artifact to disk."""
    path = plan_cache_path(cache_dir, target_repo, issue_number)
    path.parent.mkdir(parents=True, exist_ok=True)
    artifact = CachedPlanArtifact(
        target_repo=target_repo,
        issue_number=issue_number,
        fingerprint=fingerprint,
        source_run_id=source_run_id,
        source_model=source_model,
        source_route=source_route,
        architect_output=architect_output,
    )
    tmp_path = path.with_suffix(f".json.tmp.{os.getpid()}")
    tmp_path.write_text(
        json.dumps(artifact.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, path)
    return path


def invalidate_cached_plan(
    cache_dir: Path,
    *,
    target_repo: str,
    issue_number: int,
) -> bool:
    """Remove any persisted Plan cache entry for `(target_repo, issue_number)`."""
    path = plan_cache_path(cache_dir, target_repo, issue_number)
    if not path.exists():
        return False
    try:
        path.unlink()
        return True
    except OSError as exc:
        logger.debug("Could not delete cached plan %s: %s", path, exc)
        return False
