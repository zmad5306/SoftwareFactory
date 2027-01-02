"""Frontier-powered diagnosis and automated resolution for `status:blocked` and `status:needs-human` issues.

Follows VibeFab's deterministic state-machine paradigm:
- VibeFab assembles full diagnostic context deterministically from GitHub, git, and SQLite audit history.
- The configured Frontier CLI agent executes one bounded turn inside an isolated git worktree
  (pre-loaded with any existing WIP/PR branch) to diagnose the root cause and either fix code directly
  or emit a structured resolution plan.
- VibeFab deterministically verifies every code change via repo verification commands before
  committing, pushing, opening/updating the PR, and transitioning to `status:ready-for-merge`.
- Non-code fixes (issue spec/dependency repair, prerequisite issue creation, rescope routing,
  already-implemented closure, or plan-cache invalidation) are validated and applied deterministically,
  and true human blockers fail closed cleanly to `status:needs-human`.
"""

from __future__ import annotations

import difflib
import logging
import re
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from vibefab.audit import AuditStore
from vibefab.config import (
    FactoryConfig,
    ResolvedSandboxConfig,
    TargetRepoConfig,
    validate_relative_dockerfile,
)
from vibefab.frontier import (
    FrontierProvider,
    FrontierProviderError,
    FrontierProviderRegistry,
    FrontierTurnRequest,
    FrontierTurnResult,
    default_frontier_registry,
    discover_agent_files,
)
from vibefab.github_client import (
    GitHubControlPlane,
    _pr_matches_issue,
    ensure_default_labels_best_effort,
)
from vibefab.integrity import format_integrity_violations, run_diff_integrity_guards
from vibefab.issue_parser import parse_issue_metadata
from vibefab.models import (
    GitHubIssue,
    ParsedIssueMetadata,
    PullRequestInfo,
    RoleName,
    StatusLabel,
    TokenUsage,
)
from vibefab.plan_cache import invalidate_cached_plan
from vibefab.routing import find_matching_paths
from vibefab.safety import resolve_safe_path
from vibefab.workspace.base import WorkspaceHandle, WorkspaceRunner
from vibefab.workspace.docker_runner import compute_dockerfile_image_tag

logger = logging.getLogger(__name__)

BLOCK_RESOLVER_COMMENT_MARKER = "<!-- vibefab-block-resolver -->"
SANDBOX_FIX_PR_MARKER = "<!-- vibefab-sandbox-fix-pr -->"
SANDBOX_FIX_ISSUE_MARKER = "<!-- vibefab-sandbox-fix-issue -->"
SANDBOX_FIX_BRANCH_PREFIX = "vibefab/sandbox-fix-"

_META_BLOCK_RE = re.compile(
    r"<!--\s*(?:vibefab|factory)-meta\b.*?-->",
    re.DOTALL | re.IGNORECASE,
)
_FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*(?:\n|\Z)", re.DOTALL)
_DEPENDS_LINE_RE = re.compile(
    r"(?im)^([\t >*-]*(?:depends[ _-]?on|blocked[ _-]?by|dependencies)\s*:\s*)(.+)$"
)
_ISSUE_REF_RE = re.compile(r"#(\d+)")
_ANY_INT_REF_RE = re.compile(r"#?(\d+)")
_MISSING_ITEM_MARKER_RE = re.compile(
    r"<!--\s*vibefab-sandbox-missing-item:\s*([^>]+?)\s*-->",
    re.IGNORECASE,
)

BlockCategory = Literal[
    "code_or_test_failure",
    "merge_conflict",
    "missing_prerequisite",
    "spec_or_dependency_error",
    "oversized_scope",
    "already_implemented",
    "stale_plan_or_cache",
    "sandbox_tooling_gap",
    "transient_environment",
    "factory_harness_bug",
    "human_decision_required",
]

ResolutionAction = Literal[
    "code_fix_applied",
    "propose_sandbox_fix_pr",
    "update_issue_and_requeue",
    "create_prerequisites_and_requeue",
    "route_to_rescope",
    "close_already_done",
    "invalidate_plan_and_requeue",
    "escalate_needs_human",
]


class PrerequisiteIssueSpec(BaseModel):
    """Specification for a missing prerequisite issue to create on GitHub."""

    title: str
    body: str
    priority: Literal["P0", "P1", "P2", "P3"] = "P1"


class BlockDiagnosisOutput(BaseModel):
    """Structured diagnosis and remediation plan emitted by the Frontier block resolver."""

    category: BlockCategory
    action: ResolutionAction
    root_cause: str
    resolution_summary: str
    evidence: list[str] = Field(default_factory=list)
    # Used for `code_fix_applied` and `propose_sandbox_fix_pr`
    commit_message: str = ""
    pr_title: str = ""
    # Used for `propose_sandbox_fix_pr`
    sandbox_dockerfile_path: str = ""
    sandbox_fix_branch_slug: str = ""
    sandbox_missing_item: str = ""
    # Used for `update_issue_and_requeue`
    updated_issue_title: str = ""
    updated_issue_body: str = ""
    # Used for `create_prerequisites_and_requeue` and `propose_sandbox_fix_pr`
    prerequisites_to_create: list[PrerequisiteIssueSpec] = Field(default_factory=list)
    existing_prerequisite_numbers: list[int] = Field(default_factory=list)
    # Used for `route_to_rescope`
    suggested_splits: list[str] = Field(default_factory=list)
    # Used for `escalate_needs_human`
    human_action_required: str = ""
    suspected_factory_bug: bool = False


BLOCK_RESOLVER_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "category",
        "action",
        "root_cause",
        "resolution_summary",
        "evidence",
        "commit_message",
        "pr_title",
        "sandbox_dockerfile_path",
        "sandbox_fix_branch_slug",
        "sandbox_missing_item",
        "updated_issue_title",
        "updated_issue_body",
        "prerequisites_to_create",
        "existing_prerequisite_numbers",
        "suggested_splits",
        "human_action_required",
        "suspected_factory_bug",
    ],
    "properties": {
        "category": {
            "type": "string",
            "enum": [
                "code_or_test_failure",
                "merge_conflict",
                "missing_prerequisite",
                "spec_or_dependency_error",
                "oversized_scope",
                "already_implemented",
                "stale_plan_or_cache",
                "sandbox_tooling_gap",
                "transient_environment",
                "factory_harness_bug",
                "human_decision_required",
            ],
        },
        "action": {
            "type": "string",
            "enum": [
                "code_fix_applied",
                "propose_sandbox_fix_pr",
                "update_issue_and_requeue",
                "create_prerequisites_and_requeue",
                "route_to_rescope",
                "close_already_done",
                "invalidate_plan_and_requeue",
                "escalate_needs_human",
            ],
        },
        "root_cause": {"type": "string"},
        "resolution_summary": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"}},
        "commit_message": {"type": "string"},
        "pr_title": {"type": "string"},
        "sandbox_dockerfile_path": {"type": "string"},
        "sandbox_fix_branch_slug": {"type": "string"},
        "sandbox_missing_item": {"type": "string"},
        "updated_issue_title": {"type": "string"},
        "updated_issue_body": {"type": "string"},
        "prerequisites_to_create": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "body", "priority"],
                "properties": {
                    "title": {"type": "string"},
                    "body": {"type": "string"},
                    "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                },
            },
        },
        "existing_prerequisite_numbers": {"type": "array", "items": {"type": "integer"}},
        "suggested_splits": {"type": "array", "items": {"type": "string"}},
        "human_action_required": {"type": "string"},
        "suspected_factory_bug": {"type": "boolean"},
    },
}


@dataclass
class BlockResolutionOutcome:
    """Deterministic result of executing one Frontier block resolution run."""

    final_status: StatusLabel
    reason: str
    diagnosis: BlockDiagnosisOutput | None = None
    turn_result: FrontierTurnResult | None = None
    action_taken: str = "escalate_needs_human"
    resolved: bool = False
    pr_number: int | None = None
    pr_url: str | None = None
    created_issue_numbers: list[int] = field(default_factory=list)
    verification_passed: bool | None = None
    provider_error: str | None = None
    sandbox_prereq_issue_number: int | None = None
    sandbox_fix_pr_created: bool = False


def is_issue_blocked_or_needs_human(issue: GitHubIssue) -> bool:
    """Return True if an open issue currently carries `status:blocked` or `status:needs-human`."""
    if issue.state != "open" or issue.is_pull_request:
        return False
    return issue.has_label(StatusLabel.BLOCKED.value) or issue.has_label(
        StatusLabel.NEEDS_HUMAN.value
    )


def count_prior_block_resolutions(
    issue: GitHubIssue,
    existing_pr: PullRequestInfo | None = None,
) -> int:
    """Count prior Frontier block-resolver attempts recorded on this issue or its PR.

    Provider-error comments (where the CLI itself failed before producing a diagnosis)
    do not consume the issue's resolution attempt cap so fixing provider config allows
    automatic recovery.
    """
    count = 0
    seen_ids: set[int] = set()
    for c in issue.comments:
        if c.id in seen_ids:
            continue
        seen_ids.add(c.id)
        body = c.body or ""
        if BLOCK_RESOLVER_COMMENT_MARKER in body and "— Provider Error" not in body:
            count += 1
    if existing_pr is not None:
        for c in existing_pr.comments:
            if c.id in seen_ids:
                continue
            seen_ids.add(c.id)
            body = c.body or ""
            if BLOCK_RESOLVER_COMMENT_MARKER in body and "— Provider Error" not in body:
                count += 1
    return count


MAX_DAEMON_PROVIDER_ERRORS_PER_ISSUE_24H = 2


def is_rescoped_tracking_parent(
    issue: GitHubIssue,
    all_issues: list[GitHubIssue] | None = None,
) -> bool:
    """Return True when an issue is a rescoped parent with tracked child sub-issues.

    Block Resolver must never try to implement or resolve a rescoped parent story directly —
    even if it was accidentally labeled `status:needs-human` — because its work belongs to
    its linked child sub-issues.
    """
    if issue.has_label(StatusLabel.TRACKING.value):
        return True
    for c in issue.comments:
        body = c.body or ""
        if "<!-- vibefab-sub-issues:" in body or "Rescope — Sub-Issues Linked" in body:
            return True
    if all_issues:
        from vibefab.rescope.executor import parse_split_from

        for other in all_issues:
            if other.number == issue.number or other.state != "open":
                continue
            if parse_split_from(other) == issue.number:
                return True
    return False


def count_prior_block_resolver_provider_errors(
    issue: GitHubIssue,
    existing_pr: PullRequestInfo | None = None,
) -> int:
    """Count prior Provider Error (including timeout) block-resolver comments on an issue/PR."""
    count = 0
    seen_ids: set[int] = set()
    for c in issue.comments:
        if c.id in seen_ids:
            continue
        seen_ids.add(c.id)
        body = c.body or ""
        if BLOCK_RESOLVER_COMMENT_MARKER in body and "— Provider Error" in body:
            count += 1
    if existing_pr is not None:
        for c in existing_pr.comments:
            if c.id in seen_ids:
                continue
            seen_ids.add(c.id)
            body = c.body or ""
            if BLOCK_RESOLVER_COMMENT_MARKER in body and "— Provider Error" in body:
                count += 1
    return count


def select_eligible_block_resolver_issues(
    *,
    issues: list[GitHubIssue],
    open_prs: list[PullRequestInfo] | None,
    github: GitHubControlPlane,
    audit: AuditStore,
    config: FactoryConfig,
) -> list[int]:
    """Return blocked/needs-human issue numbers eligible for bounded daemon auto-resolution.

    GitHub's `list_issues` endpoint omits comment bodies, so we check SQLite audit history
    first (0 API calls) and hydrate comments via `github.get_issue()` for remaining candidates
    before checking `max_attempts_per_issue`.
    """
    br_cfg = config.block_resolver
    if not br_cfg.enabled:
        return []
    if br_cfg.max_daily_resolutions > 0:
        used_today = audit.count_block_resolutions_since(
            hours=24,
            target_repo=config.target_repo,
        )
        if used_today >= br_cfg.max_daily_resolutions:
            return []

    prs = open_prs or []
    from vibefab.github_client import _pr_matches_issue

    pr_by_issue: dict[int, PullRequestInfo] = {}
    for iss in issues:
        if not is_issue_blocked_or_needs_human(iss):
            continue
        for pr in prs:
            if _pr_matches_issue(pr, iss.number):
                pr_by_issue[iss.number] = pr
                break

    eligible: list[int] = []
    get_issue_fn = getattr(github, "get_issue", None)
    count_issue_fn = getattr(audit, "count_issue_block_resolutions", None)
    count_errors_fn = getattr(audit, "count_issue_block_resolver_errors_since", None)

    for iss in issues:
        if not is_issue_blocked_or_needs_human(iss):
            continue
        if is_rescoped_tracking_parent(iss, issues):
            continue
        audit_attempts = (
            int(count_issue_fn(iss.number, target_repo=config.target_repo))
            if callable(count_issue_fn)
            else 0
        )
        if audit_attempts >= br_cfg.max_attempts_per_issue:
            continue
        audit_errors = (
            int(count_errors_fn(iss.number, hours=24, target_repo=config.target_repo))
            if callable(count_errors_fn)
            else 0
        )
        if audit_errors >= MAX_DAEMON_PROVIDER_ERRORS_PER_ISSUE_24H:
            continue
        hydrated = iss
        if not iss.comments and callable(get_issue_fn):
            try:
                fetched = get_issue_fn(iss.number)
                if isinstance(fetched, GitHubIssue):
                    hydrated = fetched
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Could not hydrate comments for blocked issue #%d during eligibility check: %s",
                    iss.number,
                    exc,
                )
        if is_rescoped_tracking_parent(hydrated, issues):
            continue
        comment_attempts = count_prior_block_resolutions(hydrated, pr_by_issue.get(iss.number))
        comment_errors = count_prior_block_resolver_provider_errors(
            hydrated, pr_by_issue.get(iss.number)
        )
        if (
            max(audit_attempts, comment_attempts) < br_cfg.max_attempts_per_issue
            and max(audit_errors, comment_errors) < MAX_DAEMON_PROVIDER_ERRORS_PER_ISSUE_24H
        ):
            eligible.append(iss.number)
    return eligible


def _normalize_title_key(title: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", title.lower())).strip()


def _offset_inside_yaml_meta(body: str, offset: int) -> bool:
    """Return True if `offset` falls inside a `<!-- vibefab-meta -->`, `<!-- factory-meta -->`, or YAML frontmatter block."""
    for pattern in (_META_BLOCK_RE, _FRONTMATTER_RE):
        for m in pattern.finditer(body):
            if m.start() <= offset < m.end():
                return True
    return False


def merge_depends_on_into_body(body: str, dep_numbers: list[int], *, self_number: int) -> str:
    """Add `dep_numbers` to the issue body's `Depends on:` / `depends_on:` line safely.

    Preserves valid YAML list syntax (`["#15", "#8"]`) whenever the matched value uses
    bracketed list notation or lives inside a `<!-- vibefab-meta -->` / `<!-- factory-meta -->`
    or YAML frontmatter block so `issue_parser.py` never hits `yaml.YAMLError`.
    """
    cleaned_new = [n for n in dep_numbers if n > 0 and n != self_number]
    if not cleaned_new:
        return body

    text = body or ""
    match = _DEPENDS_LINE_RE.search(text)
    if match:
        prefix = match.group(1)
        existing_str = match.group(2)
        in_yaml_meta = _offset_inside_yaml_meta(text, match.start())
        is_bracketed = existing_str.strip().startswith("[")
        use_yaml_list = in_yaml_meta or is_bracketed

        existing_nums = [
            int(m)
            for m in (
                _ANY_INT_REF_RE.findall(existing_str)
                if use_yaml_list
                else _ISSUE_REF_RE.findall(existing_str)
            )
        ]
        merged: list[int] = []
        for num in [*existing_nums, *cleaned_new]:
            if num != self_number and num not in merged:
                merged.append(num)

        if use_yaml_list:
            # Quote `#N` items so the list is valid both under raw yaml.safe_load and issue_parser.py.
            formatted = "[" + ", ".join(f'"#{n}"' for n in merged) + "]"
        else:
            formatted = ", ".join(f"#{n}" for n in merged)
        replacement_line = f"{prefix}{formatted}"
        return text[: match.start()] + replacement_line + text[match.end() :]

    deps_line = "Depends on: " + ", ".join(f"#{n}" for n in dict.fromkeys(cleaned_new))
    stripped = text.rstrip()
    if not stripped:
        return deps_line + "\n"
    return f"{stripped}\n\n{deps_line}\n"


def _would_create_dependency_cycle(
    issue_number: int,
    candidate_dep: int,
    all_issues: list[GitHubIssue],
) -> bool:
    """Return True if adding `issue_number -> candidate_dep` introduces a cycle in the issue DAG."""
    if candidate_dep == issue_number:
        return True
    deps_by_issue: dict[int, list[int]] = {}
    for iss in all_issues:
        if iss.is_pull_request:
            continue
        deps_by_issue[iss.number] = list(parse_issue_metadata(iss).depends_on)

    visited: set[int] = set()
    stack: list[int] = [candidate_dep]
    while stack:
        cur = stack.pop()
        if cur == issue_number:
            return True
        if cur in visited:
            continue
        visited.add(cur)
        for nxt in deps_by_issue.get(cur, ()):
            if nxt not in visited:
                stack.append(nxt)
    return False


def _emit(
    on_event: Callable[[dict[str, Any]], None] | None,
    event_type: str,
    **fields: Any,
) -> None:
    if on_event is not None:
        try:
            on_event({"type": event_type, **fields})
        except Exception as exc:  # noqa: BLE001
            logger.debug("Block resolver event callback error: %s", exc)


def _format_recent_runs_context(
    audit: AuditStore,
    issue_number: int,
    target_repo: str,
) -> str:
    runs = audit.list_runs_for_issue(issue_number, limit=5, target_repo=target_repo)
    if not runs:
        return "(no prior VibeFab runs recorded for this issue)"
    lines: list[str] = []
    for idx, run in enumerate(runs):
        lines.append(
            f"- Run `{run.run_id}` ({run.started_at[:19]}): status=`{run.final_status.value}`, "
            f"rework_cycles={run.rework_cycles}, branch=`{run.branch_name}`, "
            f"reason={run.reason or '(none)'}"
        )
        if idx == 0:
            try:
                events = audit.get_role_events(run.run_id)
                for ev in events[-6:]:
                    role = ev.get("role", "?")
                    dec = ev.get("decision", "?")
                    structured = ev.get("structured_output")
                    summary = ""
                    if isinstance(structured, dict):
                        for k in (
                            "summary",
                            "blocked_reason",
                            "failure_summary",
                            "reason",
                            "verdict",
                        ):
                            val = structured.get(k)
                            if isinstance(val, str) and val.strip():
                                summary = val.strip()[:260]
                                break
                    lines.append(f"  - role=`{role}` decision=`{dec}` {summary}")
            except Exception as exc:  # noqa: BLE001
                logger.debug("Failed loading role events for %s: %s", run.run_id, exc)
    return "\n".join(lines)


_DOCKERFILE_USER_RE = re.compile(r"^\s*USER\s+([^\s#]+)", re.IGNORECASE)
_SANDBOX_DOCKERFILE_FORBIDDEN_ADDED_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"--privileged\b", re.IGNORECASE),
        "disallowed `--privileged` flag in sandbox Dockerfile",
    ),
    (
        re.compile(r"(?:--cap-add\b|--cap-drop\s*=?\s*none\b|cap[_-]?drop)", re.IGNORECASE),
        "disallowed capability escalation or `--cap-drop` tampering in sandbox Dockerfile",
    ),
    (
        re.compile(r"(?:--security-opt\b|seccomp\s*=\s*unconfined|apparmor\s*=\s*unconfined)", re.IGNORECASE),
        "disallowed `--security-opt` / unconfined security profile in sandbox Dockerfile",
    ),
    (
        re.compile(r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:/\S*/)?(?:ba|da|z)?sh\b", re.IGNORECASE),
        "piping remote scripts (`curl|sh` / `wget|sh`) is forbidden in sandbox Dockerfile",
    ),
    (
        re.compile(r"\bchmod\s+(?:-[a-zA-Z]+\s+)*(?:0?777|a\+rwx)\b", re.IGNORECASE),
        "world-writable `chmod 777` / `a+rwx` weakens sandbox permissions",
    ),
    (
        re.compile(r"(?:\bNOPASSWD\b|/etc/sudoers)", re.IGNORECASE),
        "passwordless sudo / `/etc/sudoers` modification is forbidden in sandbox Dockerfile",
    ),
)
_SANDBOX_FIX_BRANCH_ISSUE_RE = re.compile(r"^vibefab/sandbox-fix-issue-(\d+)\b")
_CLOSES_ISSUE_RE = re.compile(r"(?i)\b(?:closes|fixes|resolves)\s+#(\d+)\b")
_SANDBOX_EPHEMERAL_PREFIXES: tuple[str, ...] = (
    "target/",
    "node_modules/",
    ".venv/",
    "__pycache__/",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
)


def is_sandbox_fix_pr(pr: PullRequestInfo) -> bool:
    """Return True when `pr` is a human-gated sandbox Dockerfile fix PR."""
    return (pr.head_branch or "").startswith(SANDBOX_FIX_BRANCH_PREFIX) or (
        SANDBOX_FIX_PR_MARKER in (pr.body or "")
    )


def resolve_configured_sandbox_dockerfile(
    target_config: TargetRepoConfig,
    sandbox_config: ResolvedSandboxConfig | None = None,
) -> str:
    """Return the normalized repo-relative sandbox Dockerfile path (default `.vibefab/Dockerfile`)."""
    raw = (
        (sandbox_config.dockerfile if sandbox_config is not None else "")
        or (target_config.sandbox.dockerfile if target_config.sandbox is not None else "")
        or ""
    ).strip()
    if raw:
        return validate_relative_dockerfile(raw)
    return ".vibefab/Dockerfile"


def _last_dockerfile_user(content: str) -> str:
    last_user = ""
    for line in (content or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _DOCKERFILE_USER_RE.match(stripped)
        if m:
            last_user = m.group(1).strip().lower()
    return last_user


def validate_sandbox_dockerfile_changes(
    *,
    original_text: str,
    new_text: str,
    diff_text: str,
) -> list[str]:
    """Return deterministic security violations for a proposed sandbox Dockerfile edit."""
    violations: list[str] = []
    added_lines = [
        line[1:]
        for line in (diff_text or "").splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    for added in added_lines:
        stripped = added.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for pat, reason in _SANDBOX_DOCKERFILE_FORBIDDEN_ADDED_PATTERNS:
            if pat.search(stripped):
                violations.append(f"{reason}: `{stripped[:140]}`")

    orig_user = _last_dockerfile_user(original_text)
    new_user = _last_dockerfile_user(new_text)
    root_users = {"root", "0", "0:0"}
    if orig_user and orig_user not in root_users and new_user in root_users:
        violations.append(
            f"Dockerfile weakened final `USER` directive from non-root `{orig_user}` to `{new_user}`"
        )
    return violations


def validate_sandbox_dockerfile_build(
    *,
    repo_slug: str,
    context_dir: Path,
    dockerfile_rel: str,
    sandbox_config: ResolvedSandboxConfig | None,
    timeout_seconds: int = 600,
) -> tuple[bool, str]:
    """Validate an edited sandbox Dockerfile via `docker build` when a container runtime is active."""
    if sandbox_config is None or not sandbox_config.is_containerized:
        return True, "Skipped docker build check (containerized sandbox is not active)."
    runtime_bin = sandbox_config.runtime_binary
    if shutil.which(runtime_bin) is None:
        return True, f"Skipped docker build check (`{runtime_bin}` not found on PATH)."
    try:
        image_tag = compute_dockerfile_image_tag(repo_slug, context_dir, dockerfile_rel)
        dockerfile_path = resolve_safe_path(context_dir, dockerfile_rel)
    except Exception as exc:  # noqa: BLE001
        return False, f"Invalid sandbox Dockerfile path `{dockerfile_rel}`: {exc}"
    try:
        proc = subprocess.run(
            [
                runtime_bin,
                "build",
                "-f",
                str(dockerfile_path),
                "-t",
                image_tag,
                str(context_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return False, f"`{runtime_bin} build` for `{dockerfile_rel}` timed out after {timeout_seconds}s."
    except OSError as exc:
        return False, f"Failed to invoke `{runtime_bin} build` for `{dockerfile_rel}`: {exc}"

    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-800:]
        return (
            False,
            f"`{runtime_bin} build` failed for `{dockerfile_rel}` (exit {proc.returncode}): {tail}",
        )
    return True, f"`{runtime_bin} build` succeeded for `{dockerfile_rel}` (tag `{image_tag}`)."


def _read_git_head_sha(worktree_path: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _read_git_file_at_ref(worktree_path: Path, ref: str, rel_path: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "show", f"{ref}:{rel_path}"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if proc.returncode == 0:
            return proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _normalize_rel_posix(raw: str) -> str:
    cleaned = raw.strip().strip('"').replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _is_ephemeral_rel_path(rel_path: str) -> bool:
    norm = _normalize_rel_posix(rel_path)
    return any(
        norm.startswith(prefix) or f"/{prefix}" in norm
        for prefix in _SANDBOX_EPHEMERAL_PREFIXES
    )


def _collect_turn_modified_paths(worktree_path: Path, pre_turn_head_sha: str) -> list[str]:
    """Return every file touched during this resolver turn (committed or uncommitted)."""
    touched: list[str] = []
    seen: set[str] = set()

    def _add(raw_path: str) -> None:
        norm = _normalize_rel_posix(raw_path)
        if norm and not _is_ephemeral_rel_path(norm) and norm not in seen:
            seen.add(norm)
            touched.append(norm)

    try:
        status = subprocess.run(
            ["git", "status", "--porcelain", "-uall"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if status.returncode == 0:
            for line in status.stdout.splitlines():
                if len(line) < 4:
                    continue
                payload = line[3:].strip()
                if " -> " in payload:
                    old_p, new_p = payload.split(" -> ", 1)
                    _add(old_p)
                    _add(new_p)
                else:
                    _add(payload)
    except (OSError, subprocess.TimeoutExpired):
        pass

    post_head = _read_git_head_sha(worktree_path)
    if pre_turn_head_sha and post_head and post_head != pre_turn_head_sha:
        try:
            diff_names = subprocess.run(
                ["git", "diff", "--name-only", f"{pre_turn_head_sha}..HEAD"],
                cwd=str(worktree_path),
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            if diff_names.returncode == 0:
                for line in diff_names.stdout.splitlines():
                    _add(line)
        except (OSError, subprocess.TimeoutExpired):
            pass

    return touched


def _text_mentions_missing_item(text: str, missing_item: str) -> bool:
    item = (missing_item or "").strip().lower()
    if not item:
        return False
    low = (text or "").lower()
    if item in low:
        return True
    # Also match bare token without leading `-l` for linker libs.
    if item.startswith("-l") and len(item) > 2:
        return item[2:] in low
    return False


def _find_existing_sandbox_fix(
    *,
    all_issues: list[GitHubIssue],
    open_prs: list[PullRequestInfo],
    issue_number: int,
    missing_item: str,
    dockerfile_path: str,
    candidate_titles: list[str],
    explicit_prereq_nums: list[int],
) -> tuple[int | None, PullRequestInfo | None]:
    """Find an already-open sandbox-fix prerequisite issue or PR to avoid duplicates."""
    open_issues_by_num = {
        i.number: i
        for i in all_issues
        if i.state == "open" and not i.is_pull_request and i.number != issue_number
    }
    norm_candidates = {
        _normalize_title_key(t) for t in candidate_titles if t and t.strip()
    }
    norm_item = (missing_item or "").strip().lower()
    norm_df = _normalize_rel_posix(dockerfile_path).lower()

    def _pr_for_issue(iss_num: int) -> PullRequestInfo | None:
        for pr in open_prs:
            if _pr_matches_issue(pr, iss_num):
                return pr
            m_branch = _SANDBOX_FIX_BRANCH_ISSUE_RE.match(pr.head_branch or "")
            if m_branch and int(m_branch.group(1)) == iss_num:
                return pr
        return None

    # 1. Explicit existing prerequisite issue numbers suggested by Frontier
    for num in explicit_prereq_nums:
        if num in open_issues_by_num and not _would_create_dependency_cycle(
            issue_number, num, all_issues
        ):
            return num, _pr_for_issue(num)

    # 2. Existing open sandbox-fix prerequisite issues
    for iss in sorted(open_issues_by_num.values(), key=lambda x: x.number):
        if _would_create_dependency_cycle(issue_number, iss.number, all_issues):
            continue
        is_sandbox_issue = (
            SANDBOX_FIX_ISSUE_MARKER in (iss.body or "")
            or iss.has_label("sandbox")
            or (
                iss.has_label("chore")
                and ("dockerfile" in (iss.title + " " + iss.body).lower() or norm_df in (iss.body or "").lower())
            )
        )
        if not is_sandbox_issue:
            continue
        if _normalize_title_key(iss.title) in norm_candidates:
            return iss.number, _pr_for_issue(iss.number)
        m_item = _MISSING_ITEM_MARKER_RE.search(iss.body or "")
        if m_item and norm_item and m_item.group(1).strip().lower() == norm_item:
            return iss.number, _pr_for_issue(iss.number)
        if norm_item and _text_mentions_missing_item(f"{iss.title}\n{iss.body}", norm_item):
            return iss.number, _pr_for_issue(iss.number)

    # 3. Existing open sandbox-fix PRs (even if issue metadata was minimal)
    for pr in sorted(open_prs, key=lambda p: p.number):
        if not is_sandbox_fix_pr(pr):
            continue
        pr_blob = f"{pr.title}\n{pr.body}"
        pr_matches = (
            (_normalize_title_key(pr.title) in norm_candidates)
            or (norm_item and _text_mentions_missing_item(pr_blob, norm_item))
        )
        if not pr_matches:
            continue
        linked_num: int | None = None
        m_br = _SANDBOX_FIX_BRANCH_ISSUE_RE.match(pr.head_branch or "")
        if m_br:
            linked_num = int(m_br.group(1))
        if linked_num is None:
            m_close = _CLOSES_ISSUE_RE.search(pr.body or "")
            if m_close:
                linked_num = int(m_close.group(1))
        if (
            linked_num is not None
            and linked_num in open_issues_by_num
            and not _would_create_dependency_cycle(issue_number, linked_num, all_issues)
        ):
            return linked_num, pr
        return None, pr

    return None, None


def build_block_resolver_prompt(
    *,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    all_issues: list[GitHubIssue],
    existing_pr: PullRequestInfo | None,
    pr_ci_summary: str,
    recent_runs_text: str,
    git_status_text: str,
    git_diff_stat: str,
    repo_instructions: str,
    target_config: TargetRepoConfig,
    allow_code_fix: bool,
    allow_issue_updates: bool,
    allow_create_prerequisites: bool,
    allow_close_already_done: bool,
    max_prerequisite_issues: int,
    sandbox_dockerfile: str = "",
    open_prs: list[PullRequestInfo] | None = None,
) -> str:
    """Build a focused diagnostic & remediation prompt for the Frontier block resolver."""
    issues_by_num = {i.number: i for i in all_issues if not i.is_pull_request}

    sections: list[str] = [
        "You are VibeFab's Frontier Block Resolver operating inside an isolated git worktree.",
        "An issue has been parked in `status:blocked` or `status:needs-human`. Your job is to:",
        "1. Diagnose the exact root cause of the block by inspecting the issue history, comments, "
        "PR/CI feedback, git worktree state, and codebase.",
        "2. Automate the cleanest, safest fix directly — either by editing code in this worktree "
        "and running all verification commands until they pass, proposing a human-gated sandbox "
        "Dockerfile fix PR when the repo's container image is missing toolchain components, OR "
        "returning a structured remediation plan that VibeFab will apply deterministically.",
        "",
        f"## Blocked Issue #{issue.number}: {issue.title}",
        f"- **State:** `{issue.state}`",
        f"- **Labels:** {', '.join(f'`{lbl}`' for lbl in issue.labels) or '(none)'}",
        "",
        "### Issue Body",
        (issue.body or "(no issue body)").strip()[:8000],
    ]

    if metadata.depends_on:
        dep_lines = []
        for dep_num in metadata.depends_on:
            dep_obj = issues_by_num.get(dep_num)
            if dep_obj is None:
                dep_lines.append(f"- #{dep_num}: **NOT FOUND** in repository")
            else:
                dep_lines.append(
                    f"- #{dep_num} ({dep_obj.state}, labels={dep_obj.labels}): {dep_obj.title}"
                )
        sections.append("\n### Declared Dependencies\n" + "\n".join(dep_lines))

    if issue.comments:
        comment_chunks = []
        for c in issue.comments[-8:]:
            body_preview = (c.body or "").strip()[:1800]
            comment_chunks.append(
                f"#### Comment by `{c.author or 'unknown'}` ({c.created_at[:19] if c.created_at else ''})\n"
                f"{body_preview}"
            )
        sections.append("\n### Recent Issue Comments\n" + "\n\n".join(comment_chunks))

    if existing_pr is not None:
        pr_lines = [
            f"- **PR #{existing_pr.number}:** {existing_pr.title}",
            f"- **Branch:** `{existing_pr.head_branch}` -> `{existing_pr.base_branch}` (state: `{existing_pr.state}`)",
        ]
        if pr_ci_summary:
            pr_lines.append(f"- **CI / Mergeability:** {pr_ci_summary}")
        if existing_pr.comments:
            pr_lines.append("\n#### Recent PR / Merge-Gate Comments")
            for c in existing_pr.comments[-6:]:
                pr_lines.append(
                    f"- **{c.author or 'reviewer'}:** {(c.body or '').strip()[:1500]}"
                )
        sections.append("\n### Existing Pull Request\n" + "\n".join(pr_lines))

    sections.append("\n### Recent VibeFab Runs for This Issue\n" + recent_runs_text)

    if git_status_text.strip() or git_diff_stat.strip():
        git_block = []
        if git_status_text.strip():
            git_block.append(f"Git status:\n```\n{git_status_text.strip()[:1500]}\n```")
        if git_diff_stat.strip():
            git_block.append(f"Diff against base:\n```\n{git_diff_stat.strip()[:2500]}\n```")
        sections.append("\n### Current Worktree State\n" + "\n".join(git_block))

    # Provide compact inventory of open issues so Frontier can detect existing prerequisites or duplicates
    open_others = [
        i for i in all_issues if i.state == "open" and not i.is_pull_request and i.number != issue.number
    ]
    if open_others:
        inv_lines = [
            f"- #{i.number} [{', '.join(lbl for lbl in i.labels if lbl.startswith('status:') or lbl in {'chore', 'sandbox'}) or 'unlabeled'}]: {i.title}"
            for i in sorted(open_others, key=lambda x: x.number)[:40]
        ]
        sections.append("\n### Other Open Issues in Repository\n" + "\n".join(inv_lines))

    open_sandbox_prs = [pr for pr in (open_prs or []) if is_sandbox_fix_pr(pr)]
    if open_sandbox_prs:
        sections.append(
            "\n### Existing Open Sandbox-Fix PRs (Deduplicate Against These)\n"
            + "\n".join(
                f"- PR #{pr.number} (`{pr.head_branch}`): {pr.title}"
                for pr in open_sandbox_prs[:10]
            )
        )

    if repo_instructions.strip():
        sections.append("\n### Repository Instructions\n" + repo_instructions.strip()[:3000])

    verify_steps = target_config.commands.ordered_verification_steps()
    if verify_steps:
        sections.append(
            "\n### Required Verification Commands (Must ALL Exit 0 for `code_fix_applied`)\n"
            + "\n".join(f"- `{name}`: `{cmd}`" for name, cmd in verify_steps)
        )

    restricted_paths = list(
        dict.fromkeys(
            [
                *target_config.refinement.frozen_boundaries,
                *target_config.protected_paths,
            ]
        )
    )
    if restricted_paths:
        sections.append(
            "\n### Frozen / Protected Paths (Do NOT Modify)\n"
            + "\n".join(f"- `{p}`" for p in restricted_paths[:20])
        )

    eff_sandbox_df = sandbox_dockerfile.strip()
    if eff_sandbox_df:
        sections.append(
            f"\n### Target Repository Sandbox Dockerfile\n"
            f"- Configured sandbox Dockerfile: `{eff_sandbox_df}`\n"
            "- This file builds as root and is a trusted security boundary — any fix PR MUST be "
            "human-reviewed and NEVER auto-merged."
        )

    allowed_actions: list[str] = []
    if allow_code_fix:
        allowed_actions.append(
            "- `code_fix_applied`: Edit/fix the code directly in this worktree (resolving failing "
            "tests, lint/typecheck errors, merge conflicts, or Merge-gate findings), run EVERY "
            "required verification command above until all exit 0, and leave clean changes in the "
            "worktree. Do NOT run `git push`. VibeFab will deterministically re-verify, commit, "
            "push, open/update the PR, and transition the issue to `status:ready-for-merge`."
        )
    if eff_sandbox_df:
        allowed_actions.append(
            f"- `propose_sandbox_fix_pr`: Use ONLY when `category=\"sandbox_tooling_gap\"` — i.e., "
            f"the repo's sandbox container (`{eff_sandbox_df}`) is missing a required Rust target "
            f"(`rustup target add ...`), `pkg-config`/C dev library, or build CLI (`protoc`, `cmake`, "
            f"`wasm-pack`, etc.). Edit **ONLY** `{eff_sandbox_df}` (VibeFab enforces a strict "
            f"server-side allowlist and rejects edits to any other file). Install ONLY the minimal "
            f"missing package/target and NEVER weaken sandbox security (no `--privileged`, no "
            f"disabling `--cap-drop`, no `curl|sh`, no `chmod 777`, no ending as `USER root`). "
            f"Set `sandbox_dockerfile_path=\"{eff_sandbox_df}\"`, `sandbox_missing_item` (exact "
            f"missing target/lib/CLI), `commit_message`, `pr_title`, and one `[Chore]` entry in "
            f"`prerequisites_to_create` (or `existing_prerequisite_numbers` if an open sandbox-fix "
            f"issue already exists). VibeFab will validate/build the Dockerfile, push a dedicated "
            f"branch, open a **Human Review Required — Do Not Auto-Merge** PR, wire `Depends on` "
            f"onto #{issue.number}, and re-queue #{issue.number} as `status:ready`."
        )
    if allow_issue_updates:
        allowed_actions.append(
            "- `update_issue_and_requeue`: The issue spec, acceptance criteria, file paths, or "
            "`Depends on:` metadata caused the block. Provide `updated_issue_body` (complete revised "
            "markdown body) and optionally `updated_issue_title`. VibeFab will update the issue, "
            "clear the plan cache, and re-queue it."
        )
    if allow_create_prerequisites and max_prerequisite_issues > 0:
        allowed_actions.append(
            f"- `create_prerequisites_and_requeue`: A genuine prerequisite feature/module is missing "
            f"from the repo and no existing issue implements it (or link existing open issue numbers "
            f"via `existing_prerequisite_numbers`). Populate `prerequisites_to_create` (at most "
            f"{max_prerequisite_issues} atomic, concrete stories with Acceptance Criteria). VibeFab "
            f"will create them as `status:ready`, add `Depends on: #...` to issue #{issue.number}, "
            f"and set issue #{issue.number} to `status:ready` so it auto-unblocks once they merge."
        )
    allowed_actions.append(
        "- `route_to_rescope`: The issue is genuinely too broad / multi-subsystem for one story and "
        "should be decomposed via VibeFab's Rescope workflow. Populate `suggested_splits`."
    )
    if allow_close_already_done:
        allowed_actions.append(
            "- `close_already_done`: You verified directly in the current codebase (and tests) that "
            "every requirement of this issue is ALREADY implemented on the base branch. Populate "
            "`evidence` with exact file paths / symbols / test commands proving completion."
        )
    allowed_actions.append(
        "- `invalidate_plan_and_requeue`: The block was caused by a transient infra error, stale "
        "cached plan, or an already-resolved dependency. VibeFab will clear the plan cache and "
        "re-queue the issue cleanly."
    )
    allowed_actions.append(
        "- `escalate_needs_human`: Fail closed when resolving the block genuinely requires a human "
        "(missing API key/secret/credentials, external service setup, unresolvable product decision, "
        "or a VibeFab harness bug). Set `human_action_required` with crisp step-by-step instructions "
        "and set `suspected_factory_bug=true` if the failure was in VibeFab itself."
    )

    sections.append(
        "\n## Allowed Resolution Actions\n"
        + "\n".join(allowed_actions)
        + "\n\n## Strict Rules\n"
        "1. Prefer the highest-leverage safe fix: if this is a code/test/merge/UAT failure with a "
        "clear fix in the codebase, apply and verify the code fix directly (`code_fix_applied`). "
        "If the repo's custom sandbox Dockerfile is missing a required toolchain component, use "
        "`propose_sandbox_fix_pr` and edit ONLY the configured sandbox Dockerfile.\n"
        "2. NEVER weaken, delete, or skip tests to make checks pass. Preserve good existing WIP.\n"
        "3. NEVER run `git push`, `gh pr merge`, or modify files outside this worktree.\n"
        "4. If choosing a non-code action (`update_issue_and_requeue`, `create_prerequisites_and_requeue`, "
        "`route_to_rescope`, `close_already_done`, `invalidate_plan_and_requeue`, or "
        "`escalate_needs_human`), do NOT leave stray edits in the worktree.\n"
        "5. Output ONLY a single valid JSON object matching the required schema."
    )

    return "\n".join(sections)


def _format_resolver_comment(
    *,
    diagnosis: BlockDiagnosisOutput,
    action_taken: str,
    final_status: StatusLabel,
    provider: str,
    model: str,
    run_id: str,
    pr_number: int | None = None,
    created_issues: list[int] | None = None,
    verification_note: str = "",
) -> str:
    heading = (
        "### VibeFab Frontier Block Resolver — Resolved"
        if final_status != StatusLabel.NEEDS_HUMAN
        else "### VibeFab Frontier Block Resolver — Needs Human Input"
    )
    lines = [
        BLOCK_RESOLVER_COMMENT_MARKER,
        heading,
        f"- **Run:** `{run_id}` (`{provider}/{model}`)",
        f"- **Category:** `{diagnosis.category}`",
        f"- **Action taken:** `{action_taken}` → `{final_status.value}`",
        f"- **Root cause:** {diagnosis.root_cause.strip()}",
        f"- **Resolution:** {diagnosis.resolution_summary.strip()}",
    ]
    if pr_number is not None:
        lines.append(f"- **Pull Request:** #{pr_number}")
    if created_issues:
        lines.append(
            "- **Created / linked prerequisites:** "
            + ", ".join(f"#{n}" for n in created_issues)
        )
    if diagnosis.suggested_splits:
        lines.append("- **Suggested splits:**")
        lines.extend(f"  - {s}" for s in diagnosis.suggested_splits[:8])
    if diagnosis.evidence:
        lines.append("- **Evidence:**")
        lines.extend(f"  - {ev}" for ev in diagnosis.evidence[:8])
    if verification_note:
        lines.append(f"- **Verification:** {verification_note}")
    if diagnosis.suspected_factory_bug:
        lines.append("- **Note:** Suspected VibeFab harness/factory bug flagged during diagnosis.")
    if diagnosis.human_action_required.strip():
        lines.extend(
            [
                "",
                "**Action Required from Human:**",
                diagnosis.human_action_required.strip(),
            ]
        )
    return "\n".join(lines)


def _run_deterministic_verification(
    *,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    target_config: TargetRepoConfig,
    timeout_seconds: int,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Run every configured verification step deterministically inside the worktree."""
    steps = target_config.commands.ordered_verification_steps()
    results: list[dict[str, Any]] = []
    if not steps:
        return True, results, "No verification commands configured."

    for name, cmd in steps:
        res = workspace.run_command(handle, cmd, timeout_seconds=timeout_seconds)
        entry = {
            "name": name,
            "command": cmd,
            "exit_code": res.exit_code,
            "passed": res.exit_code == 0,
            "output_tail": (res.stderr or res.stdout or "").strip()[-1200:],
        }
        results.append(entry)
        if res.exit_code != 0:
            summary = (
                f"Deterministic verification failed at `{name}` (`{cmd}`, exit {res.exit_code}):\n"
                f"{entry['output_tail']}"
            )
            return False, results, summary

    return True, results, f"All {len(steps)} verification command(s) exited 0."


def _parse_diagnosis(payload: dict[str, Any]) -> BlockDiagnosisOutput:
    return BlockDiagnosisOutput.model_validate(payload)


def execute_block_resolution(
    *,
    config: FactoryConfig,
    target_config: TargetRepoConfig,
    github: GitHubControlPlane,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    audit: AuditStore,
    issue: GitHubIssue,
    all_issues: list[GitHubIssue],
    existing_pr: PullRequestInfo | None,
    run_id: str,
    registry: FrontierProviderRegistry | None = None,
    provider_override: FrontierProvider | None = None,
    cli_provider: str | None = None,
    cli_model: str | None = None,
    cli_effort: str | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    sandbox_config: ResolvedSandboxConfig | None = None,
    notifications: Any = None,
    dockerfile_validator: Callable[[Path, str, ResolvedSandboxConfig | None], tuple[bool, str]]
    | None = None,
) -> BlockResolutionOutcome:
    """Run one bounded Frontier diagnosis + deterministic resolution pass on a blocked issue."""
    br_cfg = config.block_resolver
    reg = registry or default_frontier_registry
    provider_name = (cli_provider or br_cfg.provider).strip()
    model_name = (cli_model or br_cfg.model).strip()
    effort_name = (cli_effort or br_cfg.effort).strip()
    metadata = parse_issue_metadata(issue)

    configured_dockerfile = resolve_configured_sandbox_dockerfile(target_config, sandbox_config)
    has_explicit_dockerfile = bool(
        (sandbox_config is not None and (sandbox_config.dockerfile or "").strip())
        or (target_config.sandbox is not None and (target_config.sandbox.dockerfile or "").strip())
        or (handle.worktree_path / configured_dockerfile).is_file()
    )
    prompt_sandbox_dockerfile = configured_dockerfile if has_explicit_dockerfile else ""

    _emit(
        on_event,
        "block_resolver_started",
        run_id=run_id,
        issue_number=issue.number,
        provider=provider_name,
        model=model_name,
        effort=effort_name,
    )

    # Assemble rich deterministic diagnostic context
    pr_ci_summary = ""
    if existing_pr is not None:
        get_ci = getattr(github, "get_pr_ci_status", None)
        if callable(get_ci):
            try:
                ci_status = get_ci(existing_pr.number)
                failing = [c.name for c in getattr(ci_status, "failing_checks", [])]
                pending = [c.name for c in getattr(ci_status, "pending_checks", [])]
                parts = [f"state={getattr(ci_status, 'state', 'unknown')}"]
                if getattr(ci_status, "mergeable", None) is False:
                    parts.append("mergeable=False (CONFLICT)")
                if failing:
                    parts.append(f"failing=[{', '.join(failing[:6])}]")
                if pending:
                    parts.append(f"pending=[{', '.join(pending[:6])}]")
                pr_ci_summary = ", ".join(parts)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Could not fetch PR CI status for #%d: %s", existing_pr.number, exc)

    try:
        open_prs_snapshot = github.list_open_prs()
    except Exception:  # noqa: BLE001
        open_prs_snapshot = []

    recent_runs_text = _format_recent_runs_context(audit, issue.number, config.target_repo)
    try:
        git_status_text = workspace.get_status(handle)
    except Exception:  # noqa: BLE001
        git_status_text = ""
    try:
        diff_full = workspace.get_diff(handle, against_base=True)
        changed = workspace.get_changed_files(handle)
        git_diff_stat = (
            f"Changed files ({len(changed)}): {', '.join(changed[:30])}\n"
            + diff_full[:2000]
            if changed or diff_full.strip()
            else ""
        )
    except Exception:  # noqa: BLE001
        git_diff_stat = ""

    repo_instructions = ""
    try:
        agent_files = discover_agent_files(handle.worktree_path)
        repo_instructions = "\n\n".join(
            f"### {af.path}\n{af.content[:1500]}" for af in agent_files[:2]
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Agent file discovery failed in block resolver: %s", exc)

    prompt = build_block_resolver_prompt(
        issue=issue,
        metadata=metadata,
        all_issues=all_issues,
        existing_pr=existing_pr,
        pr_ci_summary=pr_ci_summary,
        recent_runs_text=recent_runs_text,
        git_status_text=git_status_text,
        git_diff_stat=git_diff_stat,
        repo_instructions=repo_instructions,
        target_config=target_config,
        allow_code_fix=br_cfg.allow_code_fix,
        allow_issue_updates=br_cfg.allow_issue_updates,
        allow_create_prerequisites=br_cfg.allow_create_prerequisites,
        allow_close_already_done=br_cfg.allow_close_already_done,
        max_prerequisite_issues=br_cfg.max_prerequisite_issues,
        sandbox_dockerfile=prompt_sandbox_dockerfile,
        open_prs=open_prs_snapshot,
    )

    pre_turn_head_sha = _read_git_head_sha(handle.worktree_path)

    try:
        provider = provider_override or reg.create(
            provider_name,
            br_cfg.provider_options(provider_name),
        )
        turn_req = FrontierTurnRequest(
            prompt=prompt,
            worktree_path=handle.worktree_path,
            model=model_name,
            effort=effort_name,
            json_schema=BLOCK_RESOLVER_JSON_SCHEMA,
            required_keys=("category", "action", "root_cause", "resolution_summary"),
            timeout_seconds=br_cfg.timeout_seconds,
            read_only=not br_cfg.allow_code_fix,
            repo_name=config.target_repo,
            stage="block_resolver",
        )
        turn_result = provider.run_turn(
            turn_req,
            on_event=on_event,
            cancel_event=cancel_event,
        )
        diagnosis = _parse_diagnosis(turn_result.payload)
    except (FrontierProviderError, ValueError, Exception) as exc:
        err_msg = f"Frontier block resolver failed: {exc}"
        logger.warning("Block resolution failed for issue #%d: %s", issue.number, exc)
        audit.record_role_event(
            run_id=run_id,
            role=RoleName.BLOCK_RESOLVER,
            model=f"{provider_name}/{model_name}",
            iteration=1,
            decision="error",
            usage=TokenUsage(),
            transcript=[{"role": "error", "content": err_msg}],
            structured_output={"error": err_msg},
        )
        github.add_issue_comment(
            issue.number,
            "\n".join(
                [
                    BLOCK_RESOLVER_COMMENT_MARKER,
                    "### VibeFab Frontier Block Resolver — Provider Error",
                    f"- **Run:** `{run_id}` (`{provider_name}/{model_name}`)",
                    f"- **Error:** {err_msg}",
                    "- **Outcome:** Left in `status:needs-human` (fail-closed).",
                ]
            ),
        )
        github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
        return BlockResolutionOutcome(
            final_status=StatusLabel.NEEDS_HUMAN,
            reason=err_msg,
            action_taken="provider_error",
            resolved=False,
            provider_error=err_msg,
        )

    eff_provider = turn_result.provider or provider_name
    eff_model = turn_result.model or model_name
    model_tag = f"{eff_provider}/{eff_model}"

    _emit(
        on_event,
        "block_resolver_diagnosed",
        run_id=run_id,
        issue_number=issue.number,
        category=diagnosis.category,
        action=diagnosis.action,
        root_cause=diagnosis.root_cause[:400],
        resolution_summary=diagnosis.resolution_summary[:400],
    )

    action = diagnosis.action
    final_status = StatusLabel.NEEDS_HUMAN
    action_taken: str = action
    resolved = False
    pr_number: int | None = existing_pr.number if existing_pr is not None else None
    pr_url: str | None = existing_pr.html_url if existing_pr is not None else None
    created_issues: list[int] = []
    verification_passed: bool | None = None
    verification_note = ""
    reason = f"[{diagnosis.category}] {diagnosis.resolution_summary}"
    sandbox_prereq_issue_number: int | None = None
    sandbox_fix_pr_created = False

    def _checkpoint_failed_wip() -> None:
        if config.guardrails.preserve_wip_on_escalation:
            try:
                workspace.commit_all(
                    handle,
                    f"wip(resolver): unverified fix attempt for #{issue.number}",
                )
                handle.preserve_branch = True
                if config.guardrails.push_checkpoints_to_remote:
                    workspace.push_branch(handle, force_with_lease=True)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Could not checkpoint failed resolver WIP: %s", exc)

    # ------------------------------------------------------------------
    # Deterministic Execution of Diagnosed Action
    # ------------------------------------------------------------------
    if action == "code_fix_applied" and br_cfg.allow_code_fix:
        unresolved = workspace.find_unresolved_conflicts(handle)
        diff_text = workspace.get_diff(handle, against_base=True)
        changed_files = workspace.get_changed_files(handle)

        frozen_hits = find_matching_paths(
            changed_files, list(target_config.refinement.frozen_boundaries)
        )
        protected_hits = (
            []
            if br_cfg.allow_protected_paths
            else find_matching_paths(changed_files, list(target_config.protected_paths))
        )
        restricted_hits = list(dict.fromkeys([*frozen_hits, *protected_hits]))

        if unresolved:
            verification_passed = False
            verification_note = (
                f"Failed closed: unresolved merge conflict markers remain in {', '.join(unresolved)}."
            )
            action_taken = "code_fix_failed_conflicts"
            final_status = StatusLabel.NEEDS_HUMAN
            reason = verification_note
        elif not diff_text.strip() and not changed_files:
            verification_passed = False
            verification_note = (
                "Failed closed: Frontier reported `code_fix_applied` but produced zero code diff "
                "against base branch."
            )
            action_taken = "code_fix_empty_diff"
            final_status = StatusLabel.NEEDS_HUMAN
            reason = verification_note
        elif restricted_hits:
            if diff_text.strip():
                try:
                    audit.save_diff_artifact(run_id, diff_text)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Failed saving resolver diff artifact: %s", exc)
            _checkpoint_failed_wip()
            verification_passed = False
            verification_note = (
                "Failed closed: Frontier code fix modified frozen/protected path(s): "
                + ", ".join(f"`{p}`" for p in restricted_hits)
            )
            _emit(
                on_event,
                "block_resolver_verification",
                run_id=run_id,
                issue_number=issue.number,
                passed=False,
                summary=verification_note[:500],
                steps=[],
            )
            action_taken = "code_fix_protected_path_violation"
            final_status = StatusLabel.NEEDS_HUMAN
            reason = verification_note
        else:
            if diff_text.strip():
                try:
                    audit.save_diff_artifact(run_id, diff_text)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Failed saving resolver diff artifact: %s", exc)

            integrity_report = run_diff_integrity_guards(
                diff_text,
                conformance_suites=target_config.conformance_suites,
                ban_production_stubs=target_config.ban_production_stubs,
                worktree_path=handle.worktree_path,
            )
            if not integrity_report.passed:
                violation_lines = format_integrity_violations(integrity_report)
                integrity_detail = "\n".join(f"- {line}" for line in violation_lines)
                verification_passed = False
                verification_note = (
                    f"{integrity_report.summary}\n{integrity_detail}"
                    if integrity_detail
                    else integrity_report.summary
                )
                _emit(
                    on_event,
                    "block_resolver_verification",
                    run_id=run_id,
                    issue_number=issue.number,
                    passed=False,
                    summary=verification_note[:500],
                    steps=[],
                )
                _checkpoint_failed_wip()
                action_taken = "code_fix_integrity_failed"
                final_status = StatusLabel.NEEDS_HUMAN
                reason = f"Frontier code fix failed diff integrity guards: {verification_note[:400]}"
            else:
                ok, verify_results, verify_msg = _run_deterministic_verification(
                    workspace=workspace,
                    handle=handle,
                    target_config=target_config,
                    timeout_seconds=config.guardrails.command_timeout_seconds,
                )
                verification_passed = ok
                verification_note = verify_msg
                _emit(
                    on_event,
                    "block_resolver_verification",
                    run_id=run_id,
                    issue_number=issue.number,
                    passed=ok,
                    summary=verify_msg[:500],
                    steps=verify_results,
                )

                if not ok:
                    _checkpoint_failed_wip()
                    action_taken = "code_fix_verification_failed"
                    final_status = StatusLabel.NEEDS_HUMAN
                    reason = (
                        f"Frontier code fix failed deterministic verification: {verify_msg[:400]}"
                    )
                else:
                    commit_msg = (
                        diagnosis.commit_message.strip()
                        or f"fix: resolve blocked issue #{issue.number} ({diagnosis.category})"
                    )
                    workspace.commit_all(handle, commit_msg)
                    workspace.push_branch(handle, force_with_lease=True)

                    pr_title = (
                        diagnosis.pr_title.strip()
                        or (existing_pr.title if existing_pr is not None else "")
                        or f"fix(#{issue.number}): {issue.title}"
                    )
                    pr_body_lines = [
                        f"Closes #{issue.number}",
                        "",
                        "## Frontier Block Resolution",
                        f"- **Category:** `{diagnosis.category}`",
                        f"- **Root cause:** {diagnosis.root_cause.strip()}",
                        f"- **Fix:** {diagnosis.resolution_summary.strip()}",
                        f"- **Verification:** {verify_msg}",
                    ]
                    pr_info = github.open_or_update_pr(
                        head_branch=handle.branch_name,
                        base_branch=config.default_branch,
                        title=pr_title,
                        body="\n".join(pr_body_lines),
                    )
                    pr_number = pr_info.number
                    pr_url = pr_info.html_url
                    invalidate_cached_plan(
                        config.plan_cache_dir,
                        target_repo=config.target_repo,
                        issue_number=issue.number,
                    )
                    github.set_status_label(issue.number, StatusLabel.READY_FOR_MERGE)
                    final_status = StatusLabel.READY_FOR_MERGE
                    resolved = True
                    reason = (
                        f"Frontier resolved `{diagnosis.category}` on PR #{pr_info.number} "
                        f"({verify_msg}); moved to {StatusLabel.READY_FOR_MERGE.value}."
                    )

    elif action == "propose_sandbox_fix_pr":
        turn_changed = _collect_turn_modified_paths(handle.worktree_path, pre_turn_head_sha)
        declared_df = (
            _normalize_rel_posix(diagnosis.sandbox_dockerfile_path)
            if diagnosis.sandbox_dockerfile_path.strip()
            else configured_dockerfile
        )
        disallowed_files = [p for p in turn_changed if p != configured_dockerfile]
        missing_item = diagnosis.sandbox_missing_item.strip()
        candidate_titles = [
            spec.title.strip()
            for spec in diagnosis.prerequisites_to_create
            if spec.title and spec.title.strip()
        ]
        if diagnosis.pr_title.strip():
            candidate_titles.append(diagnosis.pr_title.strip())

        try:
            fresh_open_prs = github.list_open_prs()
        except Exception:  # noqa: BLE001
            fresh_open_prs = list(open_prs_snapshot)

        if declared_df != configured_dockerfile or disallowed_files:
            verification_passed = False
            bad_paths = list(
                dict.fromkeys(
                    [
                        *disallowed_files,
                        *(
                            [declared_df]
                            if declared_df != configured_dockerfile
                            else []
                        ),
                    ]
                )
            )
            verification_note = (
                f"Failed closed: `propose_sandbox_fix_pr` may only edit configured sandbox "
                f"Dockerfile `{configured_dockerfile}`, but touched/targeted disallowed path(s): "
                + ", ".join(f"`{p}`" for p in bad_paths)
            )
            _emit(
                on_event,
                "block_resolver_verification",
                run_id=run_id,
                issue_number=issue.number,
                passed=False,
                summary=verification_note[:500],
                steps=[],
            )
            action_taken = "sandbox_fix_disallowed_file_edit"
            final_status = StatusLabel.NEEDS_HUMAN
            reason = verification_note
            github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
        else:
            existing_prereq_num, existing_fix_pr = _find_existing_sandbox_fix(
                all_issues=all_issues,
                open_prs=fresh_open_prs,
                issue_number=issue.number,
                missing_item=missing_item,
                dockerfile_path=configured_dockerfile,
                candidate_titles=candidate_titles,
                explicit_prereq_nums=list(diagnosis.existing_prerequisite_numbers),
            )
            if existing_prereq_num is not None:
                updated_body = merge_depends_on_into_body(
                    issue.body or "",
                    [existing_prereq_num],
                    self_number=issue.number,
                )
                if updated_body != (issue.body or ""):
                    github.update_issue(issue.number, body=updated_body)
                invalidate_cached_plan(
                    config.plan_cache_dir,
                    target_repo=config.target_repo,
                    issue_number=issue.number,
                )
                github.set_status_label(issue.number, StatusLabel.READY)
                created_issues.append(existing_prereq_num)
                sandbox_prereq_issue_number = existing_prereq_num
                if existing_fix_pr is not None:
                    pr_number = existing_fix_pr.number
                    pr_url = existing_fix_pr.html_url
                action_taken = "propose_sandbox_fix_pr_deduplicated"
                final_status = StatusLabel.READY
                resolved = True
                verification_passed = True
                pr_note = (
                    f" (open PR #{existing_fix_pr.number}: {existing_fix_pr.html_url})"
                    if existing_fix_pr is not None
                    else ""
                )
                verification_note = (
                    f"Deduplicated against existing sandbox prerequisite #{existing_prereq_num}{pr_note}."
                )
                reason = (
                    f"[Sandbox Tooling Gap] Linked existing prerequisite #{existing_prereq_num}"
                    f"{pr_note} and moved #{issue.number} to `{StatusLabel.READY.value}`."
                )
            elif existing_fix_pr is not None:
                action_taken = "propose_sandbox_fix_pr_deduplicated_no_issue"
                final_status = StatusLabel.NEEDS_HUMAN
                resolved = False
                pr_number = existing_fix_pr.number
                pr_url = existing_fix_pr.html_url
                verification_note = (
                    f"Existing open sandbox-fix PR #{existing_fix_pr.number} "
                    f"({existing_fix_pr.html_url}) already addresses this gap without a linked open issue."
                )
                reason = f"[Sandbox Tooling Gap] {verification_note}"
                github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
            else:
                dockerfile_abs = resolve_safe_path(handle.worktree_path, configured_dockerfile)
                orig_dockerfile_text = _read_git_file_at_ref(
                    handle.worktree_path,
                    f"origin/{config.default_branch}",
                    configured_dockerfile,
                )
                new_dockerfile_text = (
                    dockerfile_abs.read_text(encoding="utf-8", errors="replace")
                    if dockerfile_abs.is_file()
                    else ""
                )
                dockerfile_diff = "".join(
                    difflib.unified_diff(
                        orig_dockerfile_text.splitlines(keepends=True),
                        new_dockerfile_text.splitlines(keepends=True),
                        fromfile=f"a/{configured_dockerfile}",
                        tofile=f"b/{configured_dockerfile}",
                    )
                )
                if not dockerfile_abs.is_file() or not dockerfile_diff.strip():
                    verification_passed = False
                    verification_note = (
                        f"Failed closed: `propose_sandbox_fix_pr` produced no diff in "
                        f"`{configured_dockerfile}` against `origin/{config.default_branch}`."
                    )
                    action_taken = "sandbox_fix_empty_diff"
                    final_status = StatusLabel.NEEDS_HUMAN
                    reason = verification_note
                    github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
                else:
                    try:
                        audit.save_diff_artifact(run_id, dockerfile_diff)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Failed saving sandbox fix diff artifact: %s", exc)

                    security_violations = validate_sandbox_dockerfile_changes(
                        original_text=orig_dockerfile_text,
                        new_text=new_dockerfile_text,
                        diff_text=dockerfile_diff,
                    )
                    integrity_report = run_diff_integrity_guards(
                        dockerfile_diff,
                        conformance_suites=target_config.conformance_suites,
                        ban_production_stubs=target_config.ban_production_stubs,
                        worktree_path=handle.worktree_path,
                    )
                    if security_violations:
                        verification_passed = False
                        verification_note = (
                            "Failed closed: proposed sandbox Dockerfile edit violates security guardrails:\n"
                            + "\n".join(f"- {v}" for v in security_violations)
                        )
                        _emit(
                            on_event,
                            "block_resolver_verification",
                            run_id=run_id,
                            issue_number=issue.number,
                            passed=False,
                            summary=verification_note[:500],
                            steps=[],
                        )
                        action_taken = "sandbox_fix_security_violation"
                        final_status = StatusLabel.NEEDS_HUMAN
                        reason = verification_note
                        github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
                    elif not integrity_report.passed:
                        violation_lines = format_integrity_violations(integrity_report)
                        integrity_detail = "\n".join(f"- {line}" for line in violation_lines)
                        verification_passed = False
                        verification_note = (
                            f"{integrity_report.summary}\n{integrity_detail}"
                            if integrity_detail
                            else integrity_report.summary
                        )
                        _emit(
                            on_event,
                            "block_resolver_verification",
                            run_id=run_id,
                            issue_number=issue.number,
                            passed=False,
                            summary=verification_note[:500],
                            steps=[],
                        )
                        action_taken = "sandbox_fix_integrity_failed"
                        final_status = StatusLabel.NEEDS_HUMAN
                        reason = (
                            f"Proposed sandbox Dockerfile fix failed diff integrity guards: "
                            f"{verification_note[:400]}"
                        )
                        github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
                    else:
                        git_ws: Any = getattr(workspace, "_git", workspace)
                        stage_branch = f"{SANDBOX_FIX_BRANCH_PREFIX}stage-{re.sub(r'[^a-z0-9-]+', '-', run_id.lower())[:24]}"
                        stage_handle: WorkspaceHandle | None = None
                        build_ok = False
                        build_note = ""
                        try:
                            stage_handle = git_ws.prepare_issue_workspace(
                                issue_number=issue.number,
                                branch_name=stage_branch,
                                base_branch=config.default_branch,
                                is_rework=False,
                            )
                            stage_df = resolve_safe_path(
                                stage_handle.worktree_path, configured_dockerfile
                            )
                            stage_df.parent.mkdir(parents=True, exist_ok=True)
                            stage_df.write_text(new_dockerfile_text, encoding="utf-8")
                            if dockerfile_validator is not None:
                                build_ok, build_note = dockerfile_validator(
                                    stage_handle.worktree_path,
                                    configured_dockerfile,
                                    sandbox_config,
                                )
                            else:
                                build_ok, build_note = validate_sandbox_dockerfile_build(
                                    repo_slug=config.target_repo,
                                    context_dir=stage_handle.worktree_path,
                                    dockerfile_rel=configured_dockerfile,
                                    sandbox_config=sandbox_config,
                                )
                        finally:
                            if stage_handle is not None:
                                try:
                                    git_ws.cleanup_workspace(stage_handle)
                                except Exception as exc:  # noqa: BLE001
                                    logger.debug("Failed cleaning staging sandbox worktree: %s", exc)

                        verification_passed = build_ok
                        verification_note = build_note
                        _emit(
                            on_event,
                            "block_resolver_verification",
                            run_id=run_id,
                            issue_number=issue.number,
                            passed=build_ok,
                            summary=build_note[:500],
                            steps=[
                                {
                                    "name": "docker_build",
                                    "command": f"docker build -f {configured_dockerfile} .",
                                    "passed": build_ok,
                                    "output_tail": build_note[-800:],
                                }
                            ],
                        )

                        if not build_ok:
                            action_taken = "sandbox_fix_build_failed"
                            final_status = StatusLabel.NEEDS_HUMAN
                            reason = (
                                f"[Sandbox Tooling Gap] Proposed `{configured_dockerfile}` fix "
                                f"failed container build validation: {build_note[:400]}"
                            )
                            github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
                        else:
                            ensure_default_labels_best_effort(
                                github, repo_name=config.target_repo
                            )
                            first_spec = (
                                diagnosis.prerequisites_to_create[0]
                                if diagnosis.prerequisites_to_create
                                else None
                            )
                            raw_prereq_title = (
                                first_spec.title.strip()
                                if first_spec is not None and first_spec.title.strip()
                                else (
                                    f"[Chore] Install `{missing_item}` in sandbox Dockerfile"
                                    if missing_item
                                    else f"[Chore] Update sandbox Dockerfile (`{configured_dockerfile}`)"
                                )
                            )
                            if not raw_prereq_title.lower().startswith("[chore]"):
                                prereq_title = f"[Chore] {raw_prereq_title}"
                            else:
                                prereq_title = raw_prereq_title
                            prereq_prio = first_spec.priority if first_spec is not None else "P1"
                            item_marker = (
                                f"<!-- vibefab-sandbox-missing-item: {missing_item} -->\n"
                                if missing_item
                                else ""
                            )
                            spec_body = (
                                first_spec.body.strip()
                                if first_spec is not None and first_spec.body.strip()
                                else (
                                    f"Missing sandbox tooling detected while running #{issue.number}.\n\n"
                                    f"- **Dockerfile:** `{configured_dockerfile}`\n"
                                    + (
                                        f"- **Missing item:** `{missing_item}`\n"
                                        if missing_item
                                        else ""
                                    )
                                    + f"- **Root cause:** {diagnosis.root_cause.strip()}\n\n"
                                    f"## Acceptance Criteria\n"
                                    f"- Human reviews and merges the linked `{configured_dockerfile}` PR.\n"
                                    f"- Blocked story #{issue.number} resumes automatically once merged."
                                )
                            )
                            prereq_body = (
                                f"{SANDBOX_FIX_ISSUE_MARKER}\n"
                                f"{item_marker}"
                                "> **Human Review Required — Do Not Auto-Merge.** "
                                "This chore tracks a sandbox Dockerfile update opened by VibeFab's "
                                "Frontier Block Resolver. It intentionally carries neither `status:ready` "
                                "nor `status:ready-for-merge`.\n\n"
                                f"{spec_body}"
                            )
                            # NEVER attach `status:ready` or `status:ready-for-merge` so VibeFab
                            # neither rebuilds this chore nor auto-merges its Dockerfile PR.
                            prereq_issue = github.create_issue(
                                title=prereq_title,
                                body=prereq_body,
                                labels=["chore", "sandbox", f"priority:{prereq_prio}"],
                            )
                            prereq_num = prereq_issue.number
                            created_issues.append(prereq_num)
                            sandbox_prereq_issue_number = prereq_num

                            fix_branch = f"{SANDBOX_FIX_BRANCH_PREFIX}issue-{prereq_num}"
                            commit_msg = (
                                diagnosis.commit_message.strip()
                                or (
                                    f"chore(sandbox): add {missing_item} to {configured_dockerfile}"
                                    if missing_item
                                    else f"chore(sandbox): update {configured_dockerfile} (#{prereq_num})"
                                )
                            )
                            fix_handle: WorkspaceHandle | None = None
                            try:
                                fix_handle = git_ws.prepare_issue_workspace(
                                    issue_number=prereq_num,
                                    branch_name=fix_branch,
                                    base_branch=config.default_branch,
                                    is_rework=False,
                                )
                                fix_df = resolve_safe_path(
                                    fix_handle.worktree_path, configured_dockerfile
                                )
                                fix_df.parent.mkdir(parents=True, exist_ok=True)
                                fix_df.write_text(new_dockerfile_text, encoding="utf-8")
                                fix_changed = [
                                    _normalize_rel_posix(p)
                                    for p in git_ws.get_changed_files(fix_handle)
                                    if not _is_ephemeral_rel_path(p)
                                ]
                                if fix_changed != [configured_dockerfile]:
                                    raise RuntimeError(
                                        f"Sandbox fix branch allowlist violation: expected only "
                                        f"`{configured_dockerfile}`, found {fix_changed}"
                                    )
                                git_ws.commit_all(fix_handle, commit_msg)
                                git_ws.push_branch(fix_handle, force_with_lease=False)
                            finally:
                                if fix_handle is not None:
                                    try:
                                        git_ws.cleanup_workspace(fix_handle)
                                    except Exception as exc:  # noqa: BLE001
                                        logger.debug(
                                            "Failed cleaning sandbox fix worktree: %s", exc
                                        )

                            pr_title = (
                                diagnosis.pr_title.strip()
                                or f"chore(sandbox): {prereq_title.removeprefix('[Chore]').strip()}"
                            )
                            pr_body_lines = [
                                SANDBOX_FIX_PR_MARKER,
                                f"Closes #{prereq_num}",
                                "",
                                "> **Human Review Required — Do Not Auto-Merge**",
                                ">",
                                f"> `{configured_dockerfile}` builds as root and defines the container "
                                "security boundary. VibeFab will **never** auto-merge this PR. "
                                "Once a human reviews and merges it, waiting stories will automatically "
                                "rebuild the content-hashed image and resume.",
                                "",
                                "## Sandbox Tooling Gap Diagnosis",
                                f"- **Affected story:** #{issue.number} ({issue.title})",
                                f"- **Prerequisite issue:** #{prereq_num}",
                                f"- **Dockerfile:** `{configured_dockerfile}`",
                                *(
                                    [f"- **Missing tooling:** `{missing_item}`"]
                                    if missing_item
                                    else []
                                ),
                                f"- **Root cause:** {diagnosis.root_cause.strip()}",
                                f"- **Summary:** {diagnosis.resolution_summary.strip()}",
                                f"- **Validation:** {build_note}",
                                "",
                                "### Diff Summary",
                                "```diff",
                                dockerfile_diff.strip()[:3000],
                                "```",
                            ]
                            pr_info = github.open_or_update_pr(
                                head_branch=fix_branch,
                                base_branch=config.default_branch,
                                title=pr_title,
                                body="\n".join(pr_body_lines),
                            )
                            add_pr_labels_fn = getattr(github, "add_pr_labels", None)
                            if callable(add_pr_labels_fn):
                                try:
                                    add_pr_labels_fn(
                                        pr_info.number,
                                        ["chore", "sandbox", "human-review-required"],
                                    )
                                except Exception as exc:  # noqa: BLE001
                                    logger.debug(
                                        "Best-effort PR labeling skipped for #%d: %s",
                                        pr_info.number,
                                        exc,
                                    )

                            pr_number = pr_info.number
                            pr_url = pr_info.html_url
                            sandbox_fix_pr_created = True

                            if not _would_create_dependency_cycle(
                                issue.number, prereq_num, all_issues
                            ):
                                updated_body = merge_depends_on_into_body(
                                    issue.body or "",
                                    [prereq_num],
                                    self_number=issue.number,
                                )
                                if updated_body != (issue.body or ""):
                                    github.update_issue(issue.number, body=updated_body)
                            invalidate_cached_plan(
                                config.plan_cache_dir,
                                target_repo=config.target_repo,
                                issue_number=issue.number,
                            )
                            github.set_status_label(issue.number, StatusLabel.READY)
                            final_status = StatusLabel.READY
                            resolved = True
                            reason = (
                                f"[Sandbox Tooling Gap] Opened human-review sandbox fix PR "
                                f"#{pr_info.number} ({pr_info.html_url}) for prerequisite #{prereq_num} "
                                f"and moved #{issue.number} to `{StatusLabel.READY.value}` "
                                f"(waiting for human merge)."
                            )

                            if notifications is not None:
                                notify_fn = getattr(notifications, "notify_sandbox_fix_pr", None)
                                if callable(notify_fn):
                                    try:
                                        notify_fn(
                                            target_repo=config.target_repo,
                                            affected_issue_number=issue.number,
                                            prereq_issue_number=prereq_num,
                                            pr_number=pr_info.number,
                                            pr_url=pr_info.html_url,
                                            dockerfile_path=configured_dockerfile,
                                            missing_item=missing_item,
                                            root_cause=diagnosis.root_cause.strip(),
                                            run_id=run_id,
                                        )
                                    except Exception as exc:  # noqa: BLE001
                                        logger.debug(
                                            "Failed emitting sandbox_fix_pr notification: %s", exc
                                        )

    elif action == "update_issue_and_requeue" and br_cfg.allow_issue_updates:
        new_title = diagnosis.updated_issue_title.strip() or None
        new_body = diagnosis.updated_issue_body.strip() or None
        if new_title or new_body:
            github.update_issue(issue.number, title=new_title, body=new_body)
        invalidate_cached_plan(
            config.plan_cache_dir,
            target_repo=config.target_repo,
            issue_number=issue.number,
        )
        requeue_status = (
            StatusLabel.CHANGES_REQUESTED if existing_pr is not None else StatusLabel.READY
        )
        github.set_status_label(issue.number, requeue_status)
        final_status = requeue_status
        resolved = True
        reason = (
            f"Updated issue #{issue.number} specification/dependencies and re-queued as "
            f"`{requeue_status.value}`: {diagnosis.resolution_summary}"
        )

    elif (
        action == "create_prerequisites_and_requeue"
        and br_cfg.allow_create_prerequisites
        and br_cfg.max_prerequisite_issues > 0
    ):
        ensure_default_labels_best_effort(github, repo_name=config.target_repo)
        existing_open_by_title = {
            _normalize_title_key(i.title): i.number
            for i in all_issues
            if i.state == "open" and not i.is_pull_request and i.number != issue.number
        }
        existing_open_nums = {
            i.number
            for i in all_issues
            if i.state == "open" and not i.is_pull_request and i.number != issue.number
        }

        dep_numbers: list[int] = []
        skipped_cyclic_deps: list[int] = []
        for num in diagnosis.existing_prerequisite_numbers:
            if num not in existing_open_nums or num in dep_numbers:
                continue
            if _would_create_dependency_cycle(issue.number, num, all_issues):
                logger.warning(
                    "Skipping cyclic prerequisite #%d for issue #%d", num, issue.number
                )
                skipped_cyclic_deps.append(num)
                continue
            dep_numbers.append(num)

        for spec in diagnosis.prerequisites_to_create[: br_cfg.max_prerequisite_issues]:
            title_clean = spec.title.strip()
            if not title_clean:
                continue
            norm = _normalize_title_key(title_clean)
            if norm in existing_open_by_title:
                matched_num = existing_open_by_title[norm]
                if matched_num not in dep_numbers:
                    if _would_create_dependency_cycle(issue.number, matched_num, all_issues):
                        logger.warning(
                            "Skipping cyclic deduplicated prerequisite #%d for issue #%d",
                            matched_num,
                            issue.number,
                        )
                        skipped_cyclic_deps.append(matched_num)
                    else:
                        dep_numbers.append(matched_num)
                continue
            prio_label = f"priority:{spec.priority}"
            prereq_body = spec.body.strip() or (
                f"Prerequisite required to unblock #{issue.number}.\n\n"
                f"## Acceptance Criteria\n- Unblocks #{issue.number}: {title_clean}\n"
            )
            created = github.create_issue(
                title=title_clean,
                body=prereq_body,
                labels=[StatusLabel.READY.value, prio_label, "story"],
            )
            created_issues.append(created.number)
            dep_numbers.append(created.number)
            existing_open_by_title[norm] = created.number

        if dep_numbers:
            updated_body = merge_depends_on_into_body(
                issue.body or "",
                dep_numbers,
                self_number=issue.number,
            )
            if updated_body != (issue.body or ""):
                github.update_issue(issue.number, body=updated_body)
            invalidate_cached_plan(
                config.plan_cache_dir,
                target_repo=config.target_repo,
                issue_number=issue.number,
            )
            github.set_status_label(issue.number, StatusLabel.READY)
            final_status = StatusLabel.READY
            resolved = True
            dep_str = ", ".join(f"#{n}" for n in dep_numbers)
            reason = (
                f"Linked prerequisite issue(s) {dep_str} and moved #{issue.number} to "
                f"`{StatusLabel.READY.value}` (waiting on dependencies)."
            )
            if skipped_cyclic_deps:
                verification_note = (
                    "Skipped cyclic prerequisite reference(s): "
                    + ", ".join(f"#{n}" for n in skipped_cyclic_deps)
                )
        else:
            action_taken = (
                "escalate_cyclic_prerequisites"
                if skipped_cyclic_deps
                else "escalate_no_prerequisites"
            )
            github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
            final_status = StatusLabel.NEEDS_HUMAN
            if skipped_cyclic_deps:
                cycle_str = ", ".join(f"#{n}" for n in skipped_cyclic_deps)
                reason = (
                    f"Skipped prerequisite(s) {cycle_str} because linking them would create a "
                    f"dependency cycle with #{issue.number}; failing closed to `status:needs-human`."
                )
                verification_note = reason
            else:
                reason = (
                    "Resolver selected `create_prerequisites_and_requeue` but supplied no valid "
                    "prerequisite issues; failing closed to `status:needs-human`."
                )

    elif action == "route_to_rescope":
        invalidate_cached_plan(
            config.plan_cache_dir,
            target_repo=config.target_repo,
            issue_number=issue.number,
        )
        github.set_status_label(issue.number, StatusLabel.NEEDS_RESCOPE)
        final_status = StatusLabel.NEEDS_RESCOPE
        resolved = True
        reason = f"Routed #{issue.number} to `{StatusLabel.NEEDS_RESCOPE.value}`: {diagnosis.resolution_summary}"

    elif action == "close_already_done" and br_cfg.allow_close_already_done:
        if not diagnosis.evidence:
            action_taken = "escalate_missing_evidence"
            github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
            final_status = StatusLabel.NEEDS_HUMAN
            reason = (
                "Resolver reported `close_already_done` without concrete file/test evidence; "
                "failing closed to `status:needs-human`."
            )
        else:
            github.set_status_label(issue.number, StatusLabel.DONE)
            github.update_issue(issue.number, state="closed")
            final_status = StatusLabel.DONE
            resolved = True
            reason = f"Closed #{issue.number} as already implemented on `{config.default_branch}`: {diagnosis.resolution_summary}"

    elif action == "invalidate_plan_and_requeue":
        invalidate_cached_plan(
            config.plan_cache_dir,
            target_repo=config.target_repo,
            issue_number=issue.number,
        )
        requeue_status = (
            StatusLabel.CHANGES_REQUESTED if existing_pr is not None else StatusLabel.READY
        )
        github.set_status_label(issue.number, requeue_status)
        final_status = requeue_status
        resolved = True
        reason = f"Cleared cached plan and re-queued #{issue.number} as `{requeue_status.value}`: {diagnosis.resolution_summary}"

    else:
        # `escalate_needs_human` or an action disallowed by config flags -> fail closed
        if action != "escalate_needs_human":
            action_taken = f"{action}_disallowed_by_config"
            reason = (
                f"Frontier recommended `{action}` but it is disabled by `block_resolver` config; "
                "posted diagnosis and paused in `status:needs-human`."
            )
        else:
            reason = (
                f"[Human Decision] {diagnosis.root_cause.strip()} "
                f"({diagnosis.human_action_required.strip() or diagnosis.resolution_summary.strip()})"
            )
        github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
        final_status = StatusLabel.NEEDS_HUMAN
        resolved = False

    # Record structured role event in SQLite audit store
    audit.record_role_event(
        run_id=run_id,
        role=RoleName.BLOCK_RESOLVER,
        model=model_tag,
        iteration=1,
        decision=action_taken,
        usage=turn_result.usage,
        transcript=[
            {"role": "user", "content": prompt[:12000]},
            {"role": "assistant", "content": turn_result.raw_text[:12000]},
        ],
        structured_output={
            **diagnosis.model_dump(),
            "action_taken": action_taken,
            "final_status": final_status.value,
            "resolved": resolved,
            "pr_number": pr_number,
            "pr_url": pr_url,
            "created_issue_numbers": created_issues,
            "sandbox_prereq_issue_number": sandbox_prereq_issue_number,
            "sandbox_fix_pr_created": sandbox_fix_pr_created,
            "verification_passed": verification_passed,
            "verification_note": verification_note,
            "summary": reason[:500],
        },
    )

    comment_body = _format_resolver_comment(
        diagnosis=diagnosis,
        action_taken=action_taken,
        final_status=final_status,
        provider=eff_provider,
        model=eff_model,
        run_id=run_id,
        pr_number=pr_number,
        created_issues=created_issues or diagnosis.existing_prerequisite_numbers,
        verification_note=verification_note,
    )
    github.add_issue_comment(issue.number, comment_body)

    _emit(
        on_event,
        "block_resolver_completed",
        run_id=run_id,
        issue_number=issue.number,
        category=diagnosis.category,
        action_taken=action_taken,
        final_status=final_status.value,
        resolved=resolved,
        pr_number=pr_number,
        pr_url=pr_url,
        created_issue_numbers=created_issues,
        sandbox_prereq_issue_number=sandbox_prereq_issue_number,
        sandbox_fix_pr_created=sandbox_fix_pr_created,
        reason=reason[:400],
    )

    return BlockResolutionOutcome(
        final_status=final_status,
        reason=reason,
        diagnosis=diagnosis,
        turn_result=turn_result,
        action_taken=action_taken,
        resolved=resolved,
        pr_number=pr_number,
        pr_url=pr_url,
        created_issue_numbers=created_issues,
        verification_passed=verification_passed,
        sandbox_prereq_issue_number=sandbox_prereq_issue_number,
        sandbox_fix_pr_created=sandbox_fix_pr_created,
    )
