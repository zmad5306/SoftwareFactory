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

import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig, TargetRepoConfig
from vibefab.frontier import (
    FrontierProvider,
    FrontierProviderError,
    FrontierProviderRegistry,
    FrontierTurnRequest,
    FrontierTurnResult,
    default_frontier_registry,
    discover_agent_files,
)
from vibefab.github_client import GitHubControlPlane, ensure_default_labels_best_effort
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
from vibefab.workspace.base import WorkspaceHandle, WorkspaceRunner

logger = logging.getLogger(__name__)

BLOCK_RESOLVER_COMMENT_MARKER = "<!-- vibefab-block-resolver -->"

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

BlockCategory = Literal[
    "code_or_test_failure",
    "merge_conflict",
    "missing_prerequisite",
    "spec_or_dependency_error",
    "oversized_scope",
    "already_implemented",
    "stale_plan_or_cache",
    "transient_environment",
    "factory_harness_bug",
    "human_decision_required",
]

ResolutionAction = Literal[
    "code_fix_applied",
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
    # Used for `code_fix_applied`
    commit_message: str = ""
    pr_title: str = ""
    # Used for `update_issue_and_requeue`
    updated_issue_title: str = ""
    updated_issue_body: str = ""
    # Used for `create_prerequisites_and_requeue`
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
                "transient_environment",
                "factory_harness_bug",
                "human_decision_required",
            ],
        },
        "action": {
            "type": "string",
            "enum": [
                "code_fix_applied",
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
    """Count prior Frontier block-resolver attempts recorded on this issue or its PR."""
    count = 0
    seen_ids: set[int] = set()
    for c in issue.comments:
        if c.id in seen_ids:
            continue
        seen_ids.add(c.id)
        if BLOCK_RESOLVER_COMMENT_MARKER in (c.body or ""):
            count += 1
    if existing_pr is not None:
        for c in existing_pr.comments:
            if c.id in seen_ids:
                continue
            seen_ids.add(c.id)
            if BLOCK_RESOLVER_COMMENT_MARKER in (c.body or ""):
                count += 1
    return count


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
) -> str:
    """Build a focused diagnostic & remediation prompt for the Frontier block resolver."""
    issues_by_num = {i.number: i for i in all_issues if not i.is_pull_request}

    sections: list[str] = [
        "You are VibeFab's Frontier Block Resolver operating inside an isolated git worktree.",
        "An issue has been parked in `status:blocked` or `status:needs-human`. Your job is to:",
        "1. Diagnose the exact root cause of the block by inspecting the issue history, comments, "
        "PR/CI feedback, git worktree state, and codebase.",
        "2. Automate the cleanest, safest fix directly — either by editing code in this worktree "
        "and running all verification commands until they pass, OR by returning a structured "
        "remediation plan that VibeFab will apply deterministically.",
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
            f"- #{i.number} [{', '.join(lbl for lbl in i.labels if lbl.startswith('status:')) or 'unlabeled'}]: {i.title}"
            for i in sorted(open_others, key=lambda x: x.number)[:40]
        ]
        sections.append("\n### Other Open Issues in Repository\n" + "\n".join(inv_lines))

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

    allowed_actions: list[str] = []
    if allow_code_fix:
        allowed_actions.append(
            "- `code_fix_applied`: Edit/fix the code directly in this worktree (resolving failing "
            "tests, lint/typecheck errors, merge conflicts, or Merge-gate findings), run EVERY "
            "required verification command above until all exit 0, and leave clean changes in the "
            "worktree. Do NOT run `git push`. VibeFab will deterministically re-verify, commit, "
            "push, open/update the PR, and transition the issue to `status:ready-for-merge`."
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
        "clear fix in the codebase, apply and verify the code fix directly (`code_fix_applied`).\n"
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
) -> BlockResolutionOutcome:
    """Run one bounded Frontier diagnosis + deterministic resolution pass on a blocked issue."""
    br_cfg = config.block_resolver
    reg = registry or default_frontier_registry
    provider_name = (cli_provider or br_cfg.provider).strip()
    model_name = (cli_model or br_cfg.model).strip()
    effort_name = (cli_effort or br_cfg.effort).strip()
    metadata = parse_issue_metadata(issue)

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
    )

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
            "created_issue_numbers": created_issues,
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
        created_issue_numbers=created_issues,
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
    )
