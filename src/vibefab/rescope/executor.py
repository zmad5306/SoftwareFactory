"""End-to-end orchestrator for automated issue rescoping, child creation, and DAG re-wiring."""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig, TargetRepoConfig
from vibefab.coordination import RepoCoordinator, default_coordinator
from vibefab.github_client import GitHubControlPlane
from vibefab.issue_parser import parse_issue_metadata
from vibefab.models import (
    GitHubIssue,
    ParsedIssueMetadata,
    Priority,
    RoleName,
    StatusLabel,
)
from vibefab.rescope.base import RescopeProvider, RescopeProviderRegistry
from vibefab.rescope.models import (
    LEGACY_RESCOPE_COMMENT_MARKER,
    PARENT_ACCEPT_COMMENT_MARKER,
    RESCOPE_COMMENT_MARKER,
    ParentAcceptanceGap,
    ParentAcceptanceVerdict,
    RescopedChildIssue,
    RescopeExecutionOutcome,
    RescopePlan,
    RescopeProviderError,
    RescopeRequest,
    RescopeRunResult,
    ResolvedRescopeSettings,
    ResolvedRescopeSkill,
)

logger = logging.getLogger(__name__)

_rescope_locks_guard = threading.Lock()
_rescope_locks: dict[tuple[str, int], threading.Lock] = {}


def _get_rescope_lock(repo_name: str, issue_number: int) -> threading.Lock:
    """Return a process-local lock serializing rescope execution per (repo, issue_number)."""
    key = (repo_name.strip().lower(), int(issue_number))
    with _rescope_locks_guard:
        lock = _rescope_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _rescope_locks[key] = lock
        return lock


def _fetch_fresh_issue(github: GitHubControlPlane, issue: GitHubIssue) -> GitHubIssue:
    """Re-fetch an issue from GitHub for concurrency/idempotency checks, falling back to `issue`."""
    get_fn = getattr(github, "get_issue", None)
    if not callable(get_fn):
        return issue
    try:
        fresh = get_fn(issue.number)
        if isinstance(fresh, GitHubIssue):
            return fresh
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not refresh issue #%d before rescope check: %s", issue.number, exc)
    return issue


def _is_issue_already_rescoped(fresh_issue: GitHubIssue) -> tuple[bool, str]:
    """Return `(True, reason)` when an issue was already rescoped into tracked sub-issues."""
    if fresh_issue.state != "open":
        return True, f"issue #{fresh_issue.number} is already {fresh_issue.state}"
    if fresh_issue.has_label(StatusLabel.TRACKING.value):
        return True, f"issue #{fresh_issue.number} is already labeled `{StatusLabel.TRACKING.value}`"
    for comment in fresh_issue.comments:
        body = comment.body or ""
        if (
            RESCOPE_COMMENT_MARKER in body or LEGACY_RESCOPE_COMMENT_MARKER in body
        ) and (
            _SUB_ISSUES_MARKER_RE.search(body) is not None
            or "Rescope — Sub-Issues Linked" in body
        ):
            return True, f"issue #{fresh_issue.number} already has linked rescoped sub-issues"
    return False, ""

DEFAULT_ISSUE_PLANNER_SKILL_PATHS = (
    Path(".agents/skills/vibefab-issue-planner/SKILL.md"),
    Path(".vibefab/skills/issue-planner/SKILL.md"),
    Path(".agents/skills/factory-issue-planner/SKILL.md"),
    Path(".agents/skills/issue-planner/SKILL.md"),
)

_FACTORY_META_BLOCK_RE = re.compile(
    r"(<!--\s*(?:vibefab|factory)-meta\s*\n)(.*?)(\n?\s*-->)",
    re.DOTALL | re.IGNORECASE,
)
_DEPENDS_LINE_RE = re.compile(
    r"(?im)^([\t >*-]*(?:depends[ _-]?on|blocked[ _-]?by|dependencies)\s*:\s*)(.+)$"
)
_SUB_ISSUES_MARKER_RE = re.compile(
    r"<!--\s*vibefab-sub-issues\s*:\s*\[([^\]]*)\]\s*-->",
    re.IGNORECASE,
)
_SPLIT_FROM_INT_RE = re.compile(r"#?(\d+)")
_PARENT_ACCEPT_FOLLOWUP_RE = re.compile(
    r"follow-up\s+integration/acceptance\s+fix\s+for\s+parent\s+story\s+#\d+",
    re.IGNORECASE,
)


def parse_split_from(issue: GitHubIssue) -> int | None:
    """Return the parent issue number recorded in `split_from` metadata, if any."""
    meta = parse_issue_metadata(issue)
    raw = meta.extra.get("split_from")
    if raw is None:
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw > 0 else None
    m = _SPLIT_FROM_INT_RE.search(str(raw))
    if not m:
        return None
    val = int(m.group(1))
    return val if val > 0 else None


def is_parent_acceptance_followup(issue: GitHubIssue) -> bool:
    """Return True if `issue` is a follow-up sub-issue filed by final parent story Frontier checks."""
    meta = parse_issue_metadata(issue)
    raw = meta.extra.get("parent_acceptance_followup")
    if isinstance(raw, bool):
        if raw:
            return True
    elif isinstance(raw, str) and raw.strip().lower() in {"true", "yes", "1"}:
        return True
    return bool(_PARENT_ACCEPT_FOLLOWUP_RE.search(issue.body or ""))



def extract_tracked_sub_issues(
    parent: GitHubIssue,
    all_issues: list[GitHubIssue] | None = None,
) -> list[int]:
    """Collect deduplicated sub-issue numbers tracked under a rescoped parent issue."""
    found: list[int] = []
    seen: set[int] = set()

    def _add(num: int) -> None:
        if num > 0 and num != parent.number and num not in seen:
            seen.add(num)
            found.append(num)

    for comment in parent.comments:
        for match in _SUB_ISSUES_MARKER_RE.finditer(comment.body or ""):
            for tok in re.findall(r"\d+", match.group(1)):
                _add(int(tok))

    if all_issues:
        for candidate in all_issues:
            if candidate.number == parent.number or candidate.is_pull_request:
                continue
            if parse_split_from(candidate) == parent.number:
                _add(candidate.number)

    return sorted(found)


def _count_prior_parent_acceptance_rounds(parent: GitHubIssue) -> int:
    """Count prior Frontier parent-acceptance verification comments posted on `parent`."""
    return sum(
        1 for c in parent.comments if PARENT_ACCEPT_COMMENT_MARKER in (c.body or "")
    )


def build_parent_story_context(
    github: GitHubControlPlane,
    issue: GitHubIssue,
    *,
    max_body_chars: int = 2400,
    max_depth: int = 5,
) -> str:
    """Build a compact, strictly boundary-framed issue ancestry block all the way up to the root User Story.

    Walks `split_from` upward (cycle-safe, up to `max_depth` hops) so deeply nested slices or
    follow-up issues (`#55 -> #38 -> #15`) see both their immediate parent/sibling map AND the
    top-level root User Story. Returns an empty string when `issue` has no `split_from` parent.
    """
    ancestors: list[GitHubIssue] = []
    visited: set[int] = {issue.number}
    current = issue
    for _ in range(max_depth):
        parent_num = parse_split_from(current)
        if parent_num is None or parent_num in visited:
            break
        try:
            parent_issue = github.get_issue(parent_num)
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "Could not load parent story #%d for #%d: %s",
                parent_num,
                current.number,
                exc,
            )
            break
        ancestors.append(parent_issue)
        visited.add(parent_issue.number)
        current = parent_issue

    if not ancestors:
        return ""

    parent = ancestors[0]
    root_story = ancestors[-1]

    siblings: list[GitHubIssue] = []
    try:
        all_issues = github.list_issues(state="all")
        issues_by_num = {i.number: i for i in all_issues if not i.is_pull_request}
        sub_nums = extract_tracked_sub_issues(parent, all_issues)
        siblings = [issues_by_num[n] for n in sub_nums if n in issues_by_num]
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not list sibling tasks for parent #%d: %s", parent.number, exc)

    def _truncate(text: str, limit: int) -> str:
        cleaned = (text or "").strip()
        if len(cleaned) > limit:
            return cleaned[:limit].rstrip() + "\n...(truncated)"
        return cleaned

    parent_body = _truncate(parent.body, max_body_chars)

    chain_labels = [f"`#{issue.number}` (this PR)"] + [
        f"`#{anc.number}` ({'Root User Story' if i == len(ancestors) - 1 else 'Parent Story'})"
        for i, anc in enumerate(ancestors)
    ]

    lines = [
        "## Parent User Story Context (Alignment Only — Do NOT Implement Sibling Tasks)",
        f"This task (`#{issue.number}`) is one implementation slice of parent User Story "
        f"**`#{parent.number}` — {parent.title}**.",
    ]
    if len(ancestors) > 1:
        lines.append(
            f"- **Full Issue Hierarchy (to Root User Story):** {' -> '.join(chain_labels)}"
        )
        lines.append(
            f"- **Root User Story:** **`#{root_story.number}` — {root_story.title}**"
        )
    lines.extend(
        [
            "",
            "**Boundary Rules (Strict):**",
            "- **For Plan / Build:** Ensure your types, APIs, schemas, error handling, and module seams "
            "align with the parent issue(s) and root User Story so sibling tasks connect cleanly. "
            "**Do NOT implement work that belongs to other sibling tasks below.**",
            "- **For Accept / Merge:** Verify this PR fits cleanly into the issue hierarchy all the way "
            "up to the root User Story and does not contradict parent requirements. **Do NOT reject this "
            "PR for parent acceptance criteria owned by upcoming sibling tasks** — a separate end-of-story "
            "Parent Acceptance check runs once all sibling tasks have merged.",
        ]
    )

    if siblings:
        lines.extend(["", "### Sibling Task Map"])
        for sub in siblings:
            if sub.number == issue.number:
                tag = "**THIS PR**"
            elif sub.state == "closed" or sub.has_label(StatusLabel.DONE.value):
                tag = "done"
            else:
                tag = "upcoming"
            lines.append(f"- `#{sub.number}` [{tag}] — {sub.title}")

    if parent_body:
        lines.extend(["", f"### Parent User Story #{parent.number} Body", parent_body])

    if len(ancestors) > 1:
        anc_budget = max(1200, max_body_chars // max(1, len(ancestors) - 1))
        for anc in ancestors[1:]:
            anc_role = "Root User Story" if anc.number == root_story.number else "Ancestor Story"
            anc_body = _truncate(anc.body, anc_budget)
            lines.extend(["", f"### {anc_role} #{anc.number}: {anc.title}"])
            if anc_body:
                lines.append(anc_body)

    return "\n".join(lines).strip()


def _refresh_worktree_to_default_branch(
    worktree_path: Path,
    default_branch: str,
) -> str | None:
    """Best-effort refresh of `worktree_path` onto `origin/<default_branch>` for parent audit.

    Returns the previous `HEAD` SHA/ref to restore in `finally`, or `None` if no switch occurred.
    """
    import subprocess

    branch = (default_branch or "main").strip() or "main"
    try:
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if status.returncode != 0 or (status.stdout or "").strip():
            return None
        prev = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        prev_ref = (prev.stdout or "").strip()
        if prev.returncode != 0 or not prev_ref:
            return None
        if prev_ref == "HEAD":
            sha = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(worktree_path),
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            prev_ref = (sha.stdout or "").strip()
            if sha.returncode != 0 or not prev_ref:
                return None

        fetch = subprocess.run(
            ["git", "fetch", "origin", branch],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if fetch.returncode != 0:
            return None
        co = subprocess.run(
            ["git", "checkout", "--detach", f"origin/{branch}"],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if co.returncode != 0:
            return None
        return prev_ref
    except Exception:  # noqa: BLE001
        return None


def _restore_worktree_ref(worktree_path: Path, prev_ref: str | None) -> None:
    """Restore worktree back to `prev_ref` after read-only parent acceptance audit."""
    if not prev_ref:
        return
    import contextlib
    import subprocess

    with contextlib.suppress(Exception):
        subprocess.run(
            ["git", "checkout", prev_ref],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )


def _load_parent_accept_skill(
    repo_path: Path,
    *,
    target_config: TargetRepoConfig | None = None,
) -> tuple[str, str]:
    """Load optional repo-specific Parent Acceptance skill (`vibefab-parent-accept`), falling back
    to `vibefab-accept` when present. Returns `(relative_path, body_text)`."""
    from vibefab.skills import (
        PHASE_SKILL_CONTRACTS,
        _parse_frontmatter,
        _resolve_explicit_phase_path,
        normalize_phase_key,
    )

    configured: dict[str, str] = {}
    if target_config is not None:
        for raw_k, raw_v in target_config.skills.phases.items():
            configured[normalize_phase_key(raw_k)] = raw_v.strip()
    if configured.get("parent_accept", "").lower() in {"disabled", "off", "none", "false"}:
        return "", ""
    for phase_key in ("parent_accept", "accept"):
        contract = PHASE_SKILL_CONTRACTS.get(phase_key)
        if contract is None:
            continue
        spec = configured.get(phase_key, "")
        if spec.lower() in {"disabled", "off", "none", "false"}:
            continue
        candidate: Path | None = None
        if spec:
            candidate = _resolve_explicit_phase_path(repo_path, spec)
        if candidate is None:
            for rel in contract.convention_paths:
                p = repo_path / rel
                if p.is_file():
                    candidate = p
                    break
        if candidate is not None and candidate.is_file():
            try:
                raw = candidate.read_text(encoding="utf-8", errors="replace")
                _fm, body, _errs = _parse_frontmatter(raw)
                text = (body or raw).strip()
                if text:
                    try:
                        rel_display = candidate.resolve().relative_to(repo_path.resolve()).as_posix()
                    except ValueError:
                        rel_display = candidate.name
                    return rel_display, text[: contract.max_chars]
            except OSError:
                continue
    return "", ""


def build_parent_acceptance_prompt(
    *,
    repo_name: str,
    parent: GitHubIssue,
    sub_issues: list[GitHubIssue],
    completed_issue: GitHubIssue,
    prior_rounds: int = 0,
    repo_instructions_source: str = "",
    repo_instructions: str = "",
    parent_accept_skill_path: str = "",
    parent_accept_skill_body: str = "",
) -> str:
    """Build the read-only Frontier verification prompt checking a `status:tracking` parent story."""
    lines = [
        f"# VibeFab Parent-Story Acceptance & Integration Verification — {repo_name} #{parent.number}",
        "",
        "All linked sub-issues for this PO-authored parent story have merged. Before VibeFab closes "
        f"parent story #{parent.number} and unblocks downstream stories, perform a strict, read-only "
        "integration and acceptance verification against the live repository.",
        "",
        "## Hard Rules",
        "- **Read-only inspection ONLY:** Do NOT modify files, run `git commit`/`git push`, or run `gh`.",
        "- Verify **every Acceptance Criterion** in the PO's parent story below is genuinely implemented "
        "and covered by real automated tests in the codebase (no stubs, mock-only shortcuts, "
        "or silently dropped criteria).",
        "- Verify **cross-sub-issue integration & wiring**: confirm the sub-issues connect cleanly "
        "end-to-end with zero orphaned interfaces, dead code paths, unwired modules/endpoints, or "
        "unexercised integration boundaries.",
        "- **Stay strictly within the PO Parent Story & repository rules:** Do NOT invent new features, "
        "stylistic nits, or requirements outside the Parent Story's Acceptance Criteria and the "
        "repository's documented invariants below.",
        "- Return `decision: \"approve\"` ONLY if every parent Acceptance Criterion and cross-sub-issue "
        "integration check passes.",
        "- If real gaps remain, return `decision: \"needs_followup\"` with **1 to 2** concrete, "
        "cohesive follow-up remediation `gaps` (each actionable as a standalone follow-up sub-issue).",
    ]

    if repo_instructions.strip():
        src_label = repo_instructions_source.strip() or "AGENTS.md"
        lines.extend(
            [
                "",
                f"## Repository Agent Instructions (`{src_label}`)",
                repo_instructions.strip(),
            ]
        )

    if parent_accept_skill_body.strip():
        skill_label = parent_accept_skill_path.strip() or "vibefab-parent-accept"
        lines.extend(
            [
                "",
                f"## Repository User-Story Acceptance Rules (`{skill_label}`)",
                parent_accept_skill_body.strip(),
            ]
        )

    lines.extend(
        [
            "",
            f"## Original PO Parent Story #{parent.number}: {parent.title}",
            f"- **Labels:** {', '.join(parent.labels) or '(none)'}",
            f"- **Verification Round:** {prior_rounds + 1}",
            f"- **Final Completed Sub-Issue:** #{completed_issue.number} ({completed_issue.title})",
            "",
            "### PO Parent Story Body (Authoritative)",
            parent.body or "(empty)",
            "",
            "## Completed Linked Sub-Issues",
        ]
    )
    for sub in sub_issues:
        summary_snippet = (sub.body or "").strip().splitlines()
        preview = " ".join(ln.strip() for ln in summary_snippet[:6] if ln.strip())[:240]
        lines.append(f"- **#{sub.number}** ({sub.state}): {sub.title}")
        if preview:
            lines.append(f"  - _{preview}_")

    lines.extend(
        [
            "",
            "## Required Output",
            "Inspect the repository files and tests relevant to this parent story, then respond ONLY "
            "with valid JSON matching `ParentAcceptanceVerdict` (`decision`, `summary`, "
            "`verified_criteria`, `gaps`, `confidence`).",
        ]
    )
    return "\n".join(lines)


def _render_followup_sub_issue_body(
    parent: GitHubIssue,
    gap: ParentAcceptanceGap,
    *,
    parent_split_depth: int = 0,
) -> str:
    """Render a targeted remediation sub-issue created by failed parent acceptance."""
    lines = [
        "<!-- vibefab-meta",
        "depends_on: []",
        f"split_from: #{parent.number}",
        f"split_depth: {max(0, int(parent_split_depth)) + 1}",
        "parent_acceptance_followup: true",
        "-->",
        "",
        f"> Follow-up integration/acceptance fix for parent story #{parent.number} (`{parent.title}`)",
        f"> Severity: `{gap.severity}`",
        "",
        "## Summary",
        gap.summary.strip() or gap.title,
        "",
        "## Acceptance Criteria",
    ]
    if gap.acceptance_criteria:
        lines.extend(f"- [ ] {ac}" for ac in gap.acceptance_criteria)
    else:
        lines.append(
            "- [ ] Close the parent acceptance gap described above with automated verification tests."
        )
    if gap.files:
        lines.extend(["", "## Relevant Files"])
        lines.extend(f"- `{f}`" for f in gap.files)
    return "\n".join(lines).strip() + "\n"


def maybe_complete_tracking_parent(
    github: GitHubControlPlane,
    completed_issue: GitHubIssue,
    *,
    config: FactoryConfig | None = None,
    target_config: TargetRepoConfig | None = None,
    worktree_path: Path | None = None,
    audit: AuditStore | None = None,
    run_id: str = "",
    iteration: int = 1,
    frontier_registry: Any | None = None,
    frontier_provider_override: Any | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    coordinator: RepoCoordinator | None = None,
    in_flight_issues_provider: Callable[[], Collection[int]] | None = None,
    _visited: set[int] | None = None,
) -> list[int]:
    """Verify and auto-close an open `status:tracking` parent issue once all sub-issues complete.

    Serialized per `(repo, parent_num)` via `RepoCoordinator.parent_accept_lock` so concurrent
    sibling completions never trigger duplicate or premature Frontier parent acceptance reviews.

    When `config` (with `rescope.verify_parent_on_complete=True`) and `worktree_path` are provided,
    runs a mandatory read-only Frontier Parent-Acceptance & Integration Verification pass before
    closing the parent:
    - `approve`: posts verification summary, sets `status:done`, closes parent, unblocks dependents.
    - `needs_followup`: keeps parent open as `status:tracking` and creates linked remediation
      sub-issue(s) (or escalates to `status:needs-human` once `parent_verify_max_rounds` is hit).
    - Provider error: fails closed by keeping parent open and escalating to `status:needs-human`.

    Never modifies the parent issue's title or body. Returns the list of parent issue numbers closed.
    """
    visited = set(_visited or set())
    visited.add(completed_issue.number)

    parent_num = parse_split_from(completed_issue)
    if parent_num is None or parent_num in visited:
        return []

    coord = coordinator or default_coordinator()
    repo_key = (
        config.target_repo if config is not None else str(getattr(github, "repo", "") or "default")
    )
    with coord.parent_accept_lock(repo_key, parent_num):
        return _maybe_complete_tracking_parent_locked(
            github=github,
            completed_issue=completed_issue,
            parent_num=parent_num,
            config=config,
            target_config=target_config,
            worktree_path=worktree_path,
            audit=audit,
            run_id=run_id,
            iteration=iteration,
            frontier_registry=frontier_registry,
            frontier_provider_override=frontier_provider_override,
            on_event=on_event,
            coordinator=coord,
            in_flight_issues_provider=in_flight_issues_provider,
            visited=visited,
        )


def _maybe_complete_tracking_parent_locked(
    *,
    github: GitHubControlPlane,
    completed_issue: GitHubIssue,
    parent_num: int,
    config: FactoryConfig | None,
    target_config: TargetRepoConfig | None,
    worktree_path: Path | None,
    audit: AuditStore | None,
    run_id: str,
    iteration: int,
    frontier_registry: Any | None,
    frontier_provider_override: Any | None,
    on_event: Callable[[dict[str, Any]], None] | None,
    coordinator: RepoCoordinator,
    in_flight_issues_provider: Callable[[], Collection[int]] | None,
    visited: set[int],
) -> list[int]:
    try:
        parent = github.get_issue(parent_num)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Unable to fetch tracking parent #%d after completing #%d: %s",
            parent_num,
            completed_issue.number,
            exc,
        )
        return []

    if parent.state != "open" or not parent.has_label(StatusLabel.TRACKING.value):
        return []

    try:
        all_issues = github.list_issues(state="all")
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Unable to list issues while checking tracking parent #%d: %s",
            parent_num,
            exc,
        )
        return []

    issues_by_num = {i.number: i for i in all_issues if not i.is_pull_request}
    sub_nums = extract_tracked_sub_issues(parent, all_issues)
    if not sub_nums:
        return []

    # Under parallel execution, never trigger parent final review while another sibling
    # sub-issue is still actively executing in the worker pool.
    in_flight_others: set[int] = set()
    if in_flight_issues_provider is not None:
        try:
            in_flight_others = {int(n) for n in in_flight_issues_provider()}
            in_flight_others.discard(completed_issue.number)
        except Exception:  # noqa: BLE001
            in_flight_others = set()
    if any(num in in_flight_others for num in sub_nums):
        logger.info(
            "Deferring parent acceptance for #%d: sibling sub-issue(s) still in flight (%s).",
            parent_num,
            sorted(num for num in sub_nums if num in in_flight_others),
        )
        return []

    def _is_sub_complete(num: int) -> bool:
        if num == completed_issue.number:
            return True
        sub = issues_by_num.get(num)
        if sub is None:
            return False
        return sub.state == "closed" or sub.has_label(StatusLabel.DONE.value)

    if not all(_is_sub_complete(num) for num in sub_nums):
        return []

    sub_issue_objs = [
        issues_by_num[n]
        for n in sub_nums
        if n in issues_by_num
    ]
    verdict: ParentAcceptanceVerdict | None = None
    model_label = ""

    should_verify_frontier = (
        config is not None
        and config.rescope.verify_parent_on_complete
        and worktree_path is not None
    )

    if should_verify_frontier:
        assert config is not None and worktree_path is not None
        from fnmatch import fnmatch
        from pathlib import PurePosixPath

        from vibefab.config import (
            DEFAULT_UAT_PROVIDER,
            FrontierTierName,
            resolve_frontier_tier,
        )
        from vibefab.frontier import FrontierTurnRequest, default_frontier_registry
        from vibefab.router import (
            compute_split_depth,
            escalate_frontier_tier,
            extract_path_hints,
        )

        prior_rounds = _count_prior_parent_acceptance_rounds(parent)
        parent_meta = parse_issue_metadata(parent)
        base_tier: FrontierTierName = config.rescope.parent_verify_tier
        tier: FrontierTierName = base_tier

        # Escalate parent acceptance to `deep` on P0 stories, follow-up rounds, or protected paths.
        path_hints = extract_path_hints(f"{parent.title}\n{parent.body}")
        high_risk_globs = (
            [*(target_config.protected_paths), *(target_config.adversarial_security_paths)]
            if target_config is not None
            else []
        )
        hits_high_risk = bool(
            high_risk_globs
            and any(
                fnmatch(p, g) or PurePosixPath(p).match(g)
                for p in path_hints
                for g in high_risk_globs
            )
        )
        if parent_meta.uat.tier is not None:
            tier = parent_meta.uat.tier
        elif parent_meta.priority == Priority.P0 or hits_high_risk:
            tier = "deep"
        elif prior_rounds >= 1:
            tier = escalate_frontier_tier(base_tier, steps=1)

        provider_name = (
            parent_meta.uat.provider
            or config.rescope.provider
            or config.external_uat.provider
            or DEFAULT_UAT_PROVIDER
        ).strip().lower()
        resolved_model, resolved_effort = resolve_frontier_tier(
            tier,
            provider_name,
            tiers=config.router.frontier_tiers,
            issue_metadata=parent_meta,
        )

        registry = frontier_registry or default_frontier_registry
        prev_ref = _refresh_worktree_to_default_branch(worktree_path, config.default_branch)
        try:
            if frontier_provider_override is not None:
                provider = frontier_provider_override
            else:
                provider_opts = config.rescope.provider_options(provider_name)
                provider = registry.create(provider_name, options=provider_opts)

            from vibefab.config import load_repo_agent_instructions

            repo_instructions_source, repo_instructions = load_repo_agent_instructions(
                worktree_path
            )
            parent_skill_path, parent_skill_body = _load_parent_accept_skill(
                worktree_path,
                target_config=target_config,
            )
            prompt = build_parent_acceptance_prompt(
                repo_name=config.target_repo,
                parent=parent,
                sub_issues=sub_issue_objs,
                completed_issue=completed_issue,
                prior_rounds=prior_rounds,
                repo_instructions_source=repo_instructions_source,
                repo_instructions=repo_instructions,
                parent_accept_skill_path=parent_skill_path,
                parent_accept_skill_body=parent_skill_body,
            )
            request = FrontierTurnRequest(
                prompt=prompt,
                worktree_path=worktree_path,
                model=provider.normalize_model(resolved_model),
                effort=provider.normalize_effort(resolved_effort),
                json_schema=ParentAcceptanceVerdict.model_json_schema(),
                required_keys=("decision", "summary"),
                timeout_seconds=config.rescope.parent_verify_timeout_seconds,
                read_only=True,
                repo_name=config.target_repo,
                stage="parent_accept",
            )
            if on_event is not None:
                on_event(
                    {
                        "type": "parent_acceptance_started",
                        "run_id": run_id,
                        "issue_number": completed_issue.number,
                        "parent_issue": parent.number,
                        "parent_title": parent.title,
                        "completed_issue": completed_issue.number,
                        "provider": provider.name,
                        "model": request.model,
                        "effort": request.effort,
                        "tier": tier,
                        "skill_path": parent_skill_path,
                        "repo_instructions_source": repo_instructions_source,
                    }
                )
            result = provider.run_turn(request, on_event=on_event)
            verdict = ParentAcceptanceVerdict.model_validate(result.payload)
            model_label = f"{result.provider}/{result.model} ({result.effort})"
            if on_event is not None:
                on_event(
                    {
                        "type": "parent_acceptance_completed",
                        "run_id": run_id,
                        "issue_number": completed_issue.number,
                        "parent_issue": parent.number,
                        "parent_title": parent.title,
                        "decision": verdict.decision,
                        "summary": verdict.summary,
                        "gaps_count": len(verdict.gaps),
                        "model": model_label,
                    }
                )
            if audit is not None and run_id:
                audit.record_role_event(
                    run_id=run_id,
                    role=RoleName.ACCEPT,
                    model=model_label,
                    iteration=iteration,
                    decision=f"parent_{verdict.decision}",
                    usage=result.usage,
                    transcript=[
                        {"role": "user", "content": prompt[:12_000]},
                        {
                            "role": "assistant",
                            "content": (result.raw_text or "")[:16_000]
                            or str(result.payload)[:16_000],
                        },
                    ],
                    structured_output={
                        "parent_issue": parent.number,
                        "completed_sub_issues": sub_nums,
                        "tier": tier,
                        "verdict": verdict.model_dump(),
                    },
                )
        except Exception as exc:  # noqa: BLE001
            # Fail closed: never rubber-stamp a tracking parent when verification fails.
            err_msg = f"Frontier parent-acceptance verification failed for #{parent.number}: {exc}"
            logger.error(err_msg)
            if on_event is not None:
                on_event(
                    {
                        "type": "parent_acceptance_completed",
                        "run_id": run_id,
                        "issue_number": completed_issue.number,
                        "parent_issue": parent.number,
                        "parent_title": parent.title,
                        "decision": "error",
                        "summary": str(exc)[:240],
                        "gaps_count": 0,
                        "model": model_label,
                    }
                )
            github.add_issue_comment(
                parent.number,
                "\n".join(
                    [
                        PARENT_ACCEPT_COMMENT_MARKER,
                        "### VibeFab Parent Acceptance — **ESCALATED (Verification Error)**",
                        f"All {len(sub_nums)} sub-issue(s) merged, but mandatory parent-level "
                        "acceptance verification could not complete (fail-closed):",
                        "",
                        f"- **Error:** `{exc}`",
                        "",
                        "Leaving this parent issue **open** and escalating to `status:needs-human`.",
                    ]
                ),
            )
            github.set_status_label(parent.number, StatusLabel.NEEDS_HUMAN)
            return []
        finally:
            _restore_worktree_ref(worktree_path, prev_ref)

        if verdict.decision == "needs_followup":
            next_round = prior_rounds + 1
            if next_round > config.rescope.parent_verify_max_rounds or not verdict.gaps:
                gap_lines = [
                    f"- **[{g.severity.upper()}] {g.title}**: {g.summary}"
                    for g in verdict.gaps
                ] or ["- (Reviewer did not emit actionable follow-up gaps.)"]
                github.add_issue_comment(
                    parent.number,
                    "\n".join(
                        [
                            PARENT_ACCEPT_COMMENT_MARKER,
                            "### VibeFab Parent Acceptance — **NEEDS HUMAN**",
                            f"- **Reviewer:** `{model_label}` (round {next_round}/{config.rescope.parent_verify_max_rounds})",
                            f"- **Summary:** {verdict.summary}",
                            "",
                            "**Remaining Gaps:**",
                            *gap_lines,
                            "",
                            "Parent acceptance round cap reached (or no structured follow-up gaps). "
                            "Leaving parent **open** and escalating to `status:needs-human`.",
                        ]
                    ),
                )
                github.set_status_label(parent.number, StatusLabel.NEEDS_HUMAN)
                return []

            max_followups = max(1, int(config.rescope.parent_verify_max_followup_issues))
            selected_gaps = verdict.gaps[:max_followups]
            parent_split_depth = compute_split_depth(
                parent,
                parent_meta,
                github=github,
                all_issues=all_issues,
            )
            followup_issues: list[GitHubIssue] = []
            linked_followups: list[int] = []

            for idx, gap in enumerate(selected_gaps, start=1):
                child_spec = RescopedChildIssue(
                    key=f"parent-accept-fix-{next_round}-{idx}",
                    title=(
                        gap.title
                        if gap.title.lstrip().startswith("[")
                        else f"[Fix] {gap.title}"
                    ),
                    summary=gap.summary,
                    acceptance_criteria=gap.acceptance_criteria,
                )
                followup_labels = _inherited_labels(parent, child_spec)
                followup_body = _render_followup_sub_issue_body(
                    parent,
                    gap,
                    parent_split_depth=parent_split_depth,
                )
                created = github.create_issue(
                    title=child_spec.title,
                    body=followup_body,
                    labels=followup_labels,
                )
                followup_issues.append(created)
                if created.database_id is not None and hasattr(github, "link_sub_issue"):
                    try:
                        if github.link_sub_issue(parent.number, created.database_id):
                            linked_followups.append(created.number)
                    except Exception as link_exc:  # noqa: BLE001
                        logger.warning(
                            "Failed to link follow-up sub-issue #%d under parent #%d: %s",
                            created.number,
                            parent.number,
                            link_exc,
                        )

            followup_nums = [f.number for f in followup_issues]
            followup_lines = [
                PARENT_ACCEPT_COMMENT_MARKER,
                "### VibeFab Parent Acceptance — **FOLLOW-UP SUB-ISSUES FILED**",
                f"- **Reviewer:** `{model_label}` (round {next_round}/{config.rescope.parent_verify_max_rounds})",
                f"- **Summary:** {verdict.summary}",
                f"<!-- vibefab-sub-issues: [{', '.join(str(n) for n in followup_nums)}] -->",
                "",
                "**Created Remediation Sub-Issues:**",
            ]
            for f_iss in followup_issues:
                ref = f"[#{f_iss.number}]({f_iss.html_url})" if f_iss.html_url else f"#{f_iss.number}"
                followup_lines.append(f"- [ ] {ref} — {f_iss.title}")
            followup_lines.append("")
            followup_lines.append(
                f"Linked {len(linked_followups)}/{len(followup_issues)} follow-up sub-issue(s). "
                "Keeping parent issue **open** (`status:tracking`) until follow-up(s) merge and "
                "parent acceptance passes."
            )
            github.add_issue_comment(parent.number, "\n".join(followup_lines))
            github.set_status_label(parent.number, StatusLabel.TRACKING)
            logger.info(
                "Parent acceptance for #%d found %d gap(s); created follow-up sub-issue(s) %s.",
                parent.number,
                len(followup_issues),
                followup_nums,
            )
            return []

    # Approved (or deterministic completion when called without Frontier config): close parent!
    lines = [
        PARENT_ACCEPT_COMMENT_MARKER if verdict is not None else RESCOPE_COMMENT_MARKER,
        "### VibeFab Parent Story Verified & Complete"
        if verdict is not None
        else "### VibeFab Sub-Issues Complete",
    ]
    if verdict is not None:
        lines.append(f"- **Verified by:** `{model_label}` (confidence: `{verdict.confidence}`)")
        lines.append(f"- **Summary:** {verdict.summary}")
        if verdict.verified_criteria:
            lines.append("")
            lines.append("**Verified Parent Acceptance Criteria:**")
            lines.extend(f"- [x] {item}" for item in verdict.verified_criteria)
        lines.append("")
    lines.append(
        f"All {len(sub_nums)} linked sub-issue(s) have completed (final: #{completed_issue.number}):"
    )
    lines.append("")
    for num in sub_nums:
        sub = issues_by_num.get(num)
        if sub is not None:
            ref = f"[#{sub.number}]({sub.html_url})" if sub.html_url else f"#{sub.number}"
            lines.append(f"- [x] {ref} — {sub.title}")
        else:
            lines.append(f"- [x] #{num}")
    lines.extend(
        [
            "",
            "Closing parent tracking issue now that every sub-issue is done"
            + (" and parent acceptance passed." if verdict is not None else "."),
        ]
    )

    github.add_issue_comment(parent.number, "\n".join(lines))
    github.set_status_label(parent.number, StatusLabel.DONE)
    github.update_issue(parent.number, state="closed")
    logger.info(
        "Auto-closed tracking parent #%d after final sub-issue #%d completed (%d sub-issues%s).",
        parent.number,
        completed_issue.number,
        len(sub_nums),
        f", verified by {model_label}" if model_label else "",
    )

    closed_parents = [parent.number]
    closed_parents.extend(
        maybe_complete_tracking_parent(
            github,
            parent,
            config=config,
            target_config=target_config,
            worktree_path=worktree_path,
            audit=audit,
            run_id=run_id,
            iteration=iteration,
            frontier_registry=frontier_registry,
            frontier_provider_override=frontier_provider_override,
            on_event=on_event,
            coordinator=coordinator,
            in_flight_issues_provider=in_flight_issues_provider,
            _visited=visited,
        )
    )
    return closed_parents


def discover_issue_planner_skill(
    worktree_path: Path,
    configured_skill: str | None = None,
) -> ResolvedRescopeSkill | None:
    """Locate an issue-planner SKILL.md inside the target repo (or VibeFab fallback)."""
    candidates: list[tuple[Path, str]] = []
    if configured_skill and configured_skill.strip():
        raw = Path(configured_skill.strip())
        if raw.is_absolute():
            candidates.append((raw, "config"))
        else:
            candidates.append((worktree_path / raw, "config"))
            candidates.append((worktree_path / ".agents/skills" / raw / "SKILL.md", "config"))

    for rel in DEFAULT_ISSUE_PLANNER_SKILL_PATHS:
        candidates.append((worktree_path / rel, "repo_convention"))

    # Also check VibeFab's bundled template skill if target repo hasn't added one yet.
    bundled_root = Path(__file__).resolve().parents[3]
    for rel in DEFAULT_ISSUE_PLANNER_SKILL_PATHS:
        candidates.append((bundled_root / rel, "bundled_template"))

    for path, source in candidates:
        if path.is_file():
            try:
                content = path.read_text(encoding="utf-8")
            except OSError:
                continue
            name = path.parent.name if path.name.upper() == "SKILL.MD" else path.stem
            return ResolvedRescopeSkill(
                name=name,
                source=source,
                path=str(path),
                instructions=content,
            )
    return None


def resolve_rescope_settings(
    config: FactoryConfig,
    worktree_path: Path,
    *,
    cli_provider: str | None = None,
    cli_model: str | None = None,
    cli_effort: str | None = None,
    cli_skill: str | None = None,
    cli_auto_apply: bool | None = None,
) -> ResolvedRescopeSettings:
    """Resolve effective rescoper settings from config + CLI overrides."""
    from vibefab.config import canonical_provider_name, default_model_for_provider

    rc = config.rescope
    provider = (cli_provider or rc.provider or "antigravity").strip().lower()
    if cli_model and cli_model.strip():
        model = cli_model.strip()
    elif cli_provider and canonical_provider_name(cli_provider) != canonical_provider_name(
        rc.provider
    ):
        model = default_model_for_provider(provider)
    else:
        model = rc.model.strip()
    effort = (cli_effort or rc.effort).strip().lower()
    skill = discover_issue_planner_skill(worktree_path, configured_skill=cli_skill or rc.skill)
    auto_apply = rc.auto_apply if cli_auto_apply is None else cli_auto_apply
    return ResolvedRescopeSettings(
        provider=provider,
        model=model,
        effort=effort,
        skill=skill,
        auto_apply=auto_apply,
        timeout_seconds=rc.timeout_seconds,
        max_child_issues=rc.max_child_issues,
        on_provider_error=rc.on_provider_error,
        provider_options=rc.provider_options(provider),
    )


def _toposort_children(children: list[RescopedChildIssue]) -> list[RescopedChildIssue]:
    """Topologically sort child issues by `depends_on_keys` and reject cyclic/unknown keys."""
    by_key: dict[str, RescopedChildIssue] = {}
    for child in children:
        key = child.key.strip()
        if not key:
            raise RescopeProviderError("Every rescoped child issue must have a non-empty `key`.")
        if key in by_key:
            raise RescopeProviderError(f"Duplicate child issue key '{key}' in RescopePlan.")
        by_key[key] = child

    in_degree: dict[str, int] = {k: 0 for k in by_key}
    dependents: dict[str, list[str]] = {k: [] for k in by_key}
    for key, child in by_key.items():
        seen_deps: set[str] = set()
        for dep_key in child.depends_on_keys:
            dep_clean = dep_key.strip()
            if not dep_clean or dep_clean in seen_deps:
                continue
            if dep_clean not in by_key:
                raise RescopeProviderError(
                    f"Child issue '{key}' references unknown depends_on_key '{dep_clean}'."
                )
            if dep_clean == key:
                raise RescopeProviderError(f"Child issue '{key}' cannot depend on itself.")
            seen_deps.add(dep_clean)
            in_degree[key] += 1
            dependents[dep_clean].append(key)

    # Preserve input order as tie-breaker for deterministic creation order.
    order_index = {child.key.strip(): idx for idx, child in enumerate(children)}
    ready = sorted([k for k, deg in in_degree.items() if deg == 0], key=lambda k: order_index[k])
    ordered: list[RescopedChildIssue] = []

    while ready:
        current = ready.pop(0)
        ordered.append(by_key[current])
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=lambda k: order_index[k])

    if len(ordered) != len(children):
        raise RescopeProviderError("Circular dependency detected among rescoped child issues.")
    return ordered


def _compute_terminal_keys(plan: RescopePlan, ordered: list[RescopedChildIssue]) -> list[str]:
    """Return child keys that downstream dependents of the parent should now depend on."""
    valid_keys = {c.key.strip() for c in ordered}
    explicit = [k.strip() for k in plan.terminal_keys if k.strip() in valid_keys]
    if explicit:
        return list(dict.fromkeys(explicit))

    # Default: all leaf/sink nodes that no other sibling child depends on.
    depended_on: set[str] = set()
    for child in ordered:
        for dep in child.depends_on_keys:
            depended_on.add(dep.strip())
    leaves = [c.key.strip() for c in ordered if c.key.strip() not in depended_on]
    return leaves or [ordered[-1].key.strip()]


def rewrite_issue_depends_on(
    body: str,
    old_issue: int,
    replacement_issues: list[int],
) -> str:
    """Replace `#old_issue` with `#r1, #r2, ...` inside `depends_on` metadata and text lines."""
    if not replacement_issues:
        return body

    repl_refs = [f"#{n}" for n in dict.fromkeys(replacement_issues)]
    token_re = re.compile(rf"(?<!\d)#{old_issue}\b")
    bare_re = re.compile(rf"(?<!\d){old_issue}\b")

    def _replace_list_segment(seg: str) -> str:
        # Preserve existing `#N` tokens while expanding `#old_issue` and deduplicating.
        if token_re.search(seg):
            updated = token_re.sub(", ".join(repl_refs), seg)
        else:
            updated = bare_re.sub(", ".join(repl_refs), seg)
        # Deduplicate `#N` references in the segment while preserving order.
        seen: set[str] = set()

        def _dedup(m: re.Match[str]) -> str:
            tok = m.group(0)
            if tok in seen:
                return ""
            seen.add(tok)
            return tok

        updated = re.sub(r"#\d+", _dedup, updated)
        updated = re.sub(r",\s*,+", ", ", updated)
        updated = re.sub(r"\[\s*,\s*", "[", updated)
        updated = re.sub(r",\s*\]", "]", updated)
        return updated.strip(" ,")

    def _rewrite_meta(match: re.Match[str]) -> str:
        prefix, inner, suffix = match.group(1), match.group(2), match.group(3)
        new_lines: list[str] = []
        for line in inner.splitlines():
            if re.match(r"^\s*(?:depends_on|blocked_by)\s*:", line, re.IGNORECASE):
                key_part, sep, val_part = line.partition(":")
                if token_re.search(val_part) or bare_re.search(val_part):
                    new_val = _replace_list_segment(val_part)
                    line = f"{key_part}{sep} {new_val}"
            new_lines.append(line)
        return prefix + "\n".join(new_lines) + suffix

    updated_body = _FACTORY_META_BLOCK_RE.sub(_rewrite_meta, body)

    def _rewrite_dep_line(match: re.Match[str]) -> str:
        prefix, val_part = match.group(1), match.group(2)
        if not token_re.search(val_part):
            return match.group(0)
        return f"{prefix}{_replace_list_segment(val_part)}"

    updated_body = _DEPENDS_LINE_RE.sub(_rewrite_dep_line, updated_body)
    return updated_body


def _inherited_labels(parent: GitHubIssue, child: RescopedChildIssue) -> list[str]:
    """Compute labels for a created child issue: preserve non-status labels + apply priority + status:ready."""
    status_vals = StatusLabel.all_values()
    result: list[str] = []
    seen_lower: set[str] = set()

    def _add(lbl: str) -> None:
        clean = lbl.strip()
        if not clean or clean.lower() in seen_lower:
            return
        seen_lower.add(clean.lower())
        result.append(clean)

    for lbl in parent.labels:
        low = lbl.lower()
        if low in status_vals or low == "epic":
            continue
        if child.priority is not None and Priority.from_label(lbl) is not None:
            continue
        _add(lbl)

    if child.priority is not None:
        _add(f"priority:{child.priority}")
    for lbl in child.extra_labels:
        if lbl.lower() not in status_vals:
            _add(lbl)

    _add(StatusLabel.READY.value)
    return result


def render_child_issue_body(
    parent: GitHubIssue,
    child: RescopedChildIssue,
    resolved_deps: list[int],
    *,
    parent_split_depth: int = 0,
) -> str:
    """Render a VibeFab-ready GitHub issue body for a rescoped child story."""
    deps_yaml = "[" + ", ".join(f"#{n}" for n in resolved_deps) + "]"
    lines: list[str] = [
        "<!-- vibefab-meta",
        f"depends_on: {deps_yaml}",
        f"split_from: #{parent.number}",
        f"split_depth: {max(0, int(parent_split_depth)) + 1}",
        "-->",
        "",
        f"> Split from #{parent.number} (`{parent.title}`)",
        "",
        "## Summary",
        child.summary.strip() or child.title,
        "",
        "## Acceptance Criteria",
    ]
    if child.acceptance_criteria:
        lines.extend(f"- [ ] {ac}" for ac in child.acceptance_criteria)
    else:
        lines.append("- [ ] Implementation satisfies the story summary with automated tests.")

    if child.technical_notes:
        lines.extend(["", "## Technical Notes"])
        lines.extend(f"- {note}" for note in child.technical_notes)

    if child.out_of_scope:
        lines.extend(["", "## Out of Scope"])
        lines.extend(f"- {item}" for item in child.out_of_scope)

    return "\n".join(lines).strip() + "\n"


def render_rescope_comment(
    *,
    parent: GitHubIssue,
    result: RescopeRunResult,
    applied: bool,
    created_issues: list[GitHubIssue],
    rewired_dependents: list[int],
    scope_issues: list[str],
    linked_sub_issues: list[int] | None = None,
) -> str:
    """Build a structured GitHub comment documenting a rescope decomposition or dry-run proposal."""
    del parent
    plan = result.plan
    heading = (
        "### VibeFab Automated Rescope — Sub-Issues Linked"
        if applied
        else "### VibeFab Automated Rescope — Proposed Split (Dry Run)"
    )
    lines = [
        RESCOPE_COMMENT_MARKER,
        heading,
        f"- **Provider:** `{result.provider}` (`{result.model}`, effort=`{result.effort}`)",
        f"- **Decision:** `{plan.decision}` (confidence: `{plan.confidence}`)",
    ]
    if result.skill_used:
        lines.append(f"- **Skill:** `{result.skill_used}`")
    if scope_issues:
        lines.append("")
        lines.append("**Scope Check Findings:**")
        lines.extend(f"- {item}" for item in scope_issues)
    if plan.rationale:
        lines.append("")
        lines.append(f"**Rationale:** {plan.rationale}")

    if applied and created_issues:
        sub_nums = [issue.number for issue in created_issues]
        lines.append(f"<!-- vibefab-sub-issues: [{', '.join(str(n) for n in sub_nums)}] -->")
        lines.append("")
        lines.append("**Created Sub-Issues:**")
        for issue in created_issues:
            ref = f"#{issue.number}"
            if issue.html_url:
                ref = f"[#{issue.number}]({issue.html_url})"
            lines.append(f"- [ ] {ref} — {issue.title}")
        linked_count = len(linked_sub_issues or [])
        lines.append("")
        if linked_count:
            lines.append(
                f"Linked {linked_count}/{len(created_issues)} sub-issue(s) via GitHub Sub-issues. "
                "This parent issue stays **open and unmodified** (`status:tracking`) and will "
                "auto-close once all sub-issues complete."
            )
        else:
            lines.append(
                "This parent issue stays **open and unmodified** (`status:tracking`) and will "
                "auto-close once all sub-issues complete."
            )
        if rewired_dependents:
            rewired_str = ", ".join(f"#{n}" for n in rewired_dependents)
            lines.append("")
            lines.append(
                f"**Re-wired Downstream Dependencies:** Updated `depends_on` references in {rewired_str}."
            )
    elif not applied and plan.children:
        lines.append("")
        lines.append("**Proposed Child Issues (not yet created; `rescope.auto_apply: false`):**")
        for child in plan.children:
            deps = ", ".join(child.depends_on_keys) if child.depends_on_keys else "none"
            lines.append(f"- **`[{child.key}]` {child.title}** _(depends on: {deps})_")
            if child.summary:
                lines.append(f"  - {child.summary}")

    return "\n".join(lines)


def build_rescope_prompt(
    *,
    repo_name: str,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    scope_issues: list[str],
    suggested_splits: list[str],
    open_issues: list[GitHubIssue],
    skill: ResolvedRescopeSkill | None,
) -> str:
    """Build the headless prompt sent to the RescopeProvider."""
    lines = [
        f"# VibeFab Automated Issue Rescoping — {repo_name} #{issue.number}",
        "",
        "You are decomposing an oversized or multi-concern GitHub issue into cohesive, "
        "human-recognizable sub-issues suitable for VibeFab's Frontier Plan + Multi-Step Fresh-Context Local Build pipeline.",
        "",
        "## Hard Rules",
        "- Do NOT run `gh issue create`, `gh issue edit`, `git push`, or mutate GitHub directly — "
        "VibeFab deterministically creates the sub-issues, links them under this open parent issue (`status:tracking`) without modifying the PO's issue body, and auto-closes the parent once all sub-issues complete.",
        "- Do NOT modify any files in the repository worktree.",
        "- Prefer **2 to 4 cohesive, human-recognizable sub-stories** (~400-1,800 LOC each, 1 end-to-end capability/driver/vertical slice across <=2-3 subsystems, 2-5 concrete Acceptance Criteria). Multi-step Build handles internal step-by-step decomposition on a single branch — do NOT shatter one coherent feature into 6+ tiny micro-slices.",
        "- Never bundle multiple independent product tracks, unrelated cloud drivers, or an OS/Valgrind harness with raw FFI in one child.",
        "- Ensure `depends_on_keys` forms a valid acyclic DAG (no cycles).",
        "",
    ]

    if skill and skill.instructions:
        lines.extend(
            [
                f"## Issue Planner Skill (`{skill.name}`)",
                skill.instructions[:12000],
                "",
            ]
        )

    lines.extend(
        [
            f"## Oversized Issue #{issue.number}: {issue.title}",
            f"- **Labels:** {', '.join(issue.labels) or '(none)'}",
            f"- **Current `depends_on`:** {metadata.depends_on}",
            "",
            "### Body",
            issue.body or "(empty)",
            "",
        ]
    )

    if scope_issues:
        lines.append("## Product Owner Scope Check Findings")
        lines.extend(f"- {item}" for item in scope_issues)
        lines.append("")

    if suggested_splits:
        lines.append("## Product Owner Suggested Splits (Hint)")
        lines.extend(f"- {item}" for item in suggested_splits)
        lines.append("")

    downstream = [
        other
        for other in open_issues
        if other.number != issue.number and issue.number in parse_issue_metadata(other).depends_on
    ]
    if downstream:
        lines.append("## Downstream Issues Currently Depending on This Issue")
        lines.extend(f"- #{d.number}: {d.title}" for d in downstream[:20])
        lines.append("")

    lines.extend(
        [
            "## Required Output",
            "Inspect the repository if helpful (read-only), then respond ONLY with valid JSON "
            "matching the RescopePlan schema (`decision`, `rationale`, `children`, `terminal_keys`, `confidence`).",
        ]
    )
    return "\n".join(lines)


def execute_rescope(
    *,
    config: FactoryConfig,
    target_config: TargetRepoConfig | None,
    github: GitHubControlPlane,
    worktree_path: Path,
    audit: AuditStore,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    run_id: str,
    iteration: int,
    scope_issues: list[str] | None = None,
    suggested_splits: list[str] | None = None,
    registry: RescopeProviderRegistry | None = None,
    provider_override: RescopeProvider | None = None,
    cli_provider: str | None = None,
    cli_model: str | None = None,
    cli_effort: str | None = None,
    cli_skill: str | None = None,
    cli_auto_apply: bool | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> RescopeExecutionOutcome:
    """Run an extensible rescope provider and apply (or propose) the split on GitHub."""
    del target_config
    with _get_rescope_lock(config.target_repo, issue.number):
        return _execute_rescope_locked(
            config=config,
            github=github,
            worktree_path=worktree_path,
            audit=audit,
            issue=issue,
            metadata=metadata,
            run_id=run_id,
            iteration=iteration,
            scope_issues=scope_issues,
            suggested_splits=suggested_splits,
            registry=registry,
            provider_override=provider_override,
            cli_provider=cli_provider,
            cli_model=cli_model,
            cli_effort=cli_effort,
            cli_skill=cli_skill,
            cli_auto_apply=cli_auto_apply,
            on_event=on_event,
        )


def _execute_rescope_locked(
    *,
    config: FactoryConfig,
    github: GitHubControlPlane,
    worktree_path: Path,
    audit: AuditStore,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    run_id: str,
    iteration: int,
    scope_issues: list[str] | None = None,
    suggested_splits: list[str] | None = None,
    registry: RescopeProviderRegistry | None = None,
    provider_override: RescopeProvider | None = None,
    cli_provider: str | None = None,
    cli_model: str | None = None,
    cli_effort: str | None = None,
    cli_skill: str | None = None,
    cli_auto_apply: bool | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> RescopeExecutionOutcome:
    from vibefab.rescope import create_default_rescope_registry

    settings = resolve_rescope_settings(
        config,
        worktree_path,
        cli_provider=cli_provider,
        cli_model=cli_model,
        cli_effort=cli_effort,
        cli_skill=cli_skill,
        cli_auto_apply=cli_auto_apply,
    )

    # Idempotency guard: if another worker already rescoped this issue (e.g., while we waited
    # on the per-issue lock or across overlapping scheduler ticks), skip creating duplicates.
    fresh_before = _fetch_fresh_issue(github, issue)
    already_done, already_reason = _is_issue_already_rescoped(fresh_before)
    if already_done:
        logger.info("Skipping duplicate rescope of #%d: %s", issue.number, already_reason)
        return RescopeExecutionOutcome(
            executed=False,
            decision="skipped",
            final_status=StatusLabel.TRACKING,
            reason=f"Skipped duplicate rescope of #{issue.number}: {already_reason}.",
            settings=settings,
        )

    if provider_override is not None:
        provider = provider_override
    else:
        reg = registry or create_default_rescope_registry()
        try:
            provider = reg.create(settings.provider, settings.provider_options)
        except RescopeProviderError as exc:
            return _handle_provider_failure(
                github=github,
                issue=issue,
                settings=settings,
                error_msg=str(exc),
            )

    available, avail_detail = provider.is_available()
    if not available:
        return _handle_provider_failure(
            github=github,
            issue=issue,
            settings=settings,
            error_msg=avail_detail,
        )

    open_issues = github.list_issues(state="open")
    prompt = build_rescope_prompt(
        repo_name=config.target_repo,
        issue=issue,
        metadata=metadata,
        scope_issues=list(scope_issues or []),
        suggested_splits=list(suggested_splits or []),
        open_issues=open_issues,
        skill=settings.skill,
    )
    request = RescopeRequest(
        repo_name=config.target_repo,
        worktree_path=worktree_path,
        issue=issue,
        metadata=metadata,
        scope_issues=list(scope_issues or []),
        suggested_splits=list(suggested_splits or []),
        prompt=prompt,
        settings=settings,
    )

    try:
        result = provider.run_rescope(request, on_event=on_event)
        plan = result.plan
        if plan.decision == "split":
            if len(plan.children) < 2:
                raise RescopeProviderError(
                    f"RescopePlan decision='split' must produce at least 2 child issues (got {len(plan.children)})."
                )
            if settings.max_child_issues > 0 and len(plan.children) > settings.max_child_issues:
                raise RescopeProviderError(
                    f"RescopePlan produced {len(plan.children)} child issues, exceeding "
                    f"max_child_issues={settings.max_child_issues}."
                )
            ordered_children = _toposort_children(plan.children)
        else:
            ordered_children = []
    except Exception as exc:  # noqa: BLE001
        return _handle_provider_failure(
            github=github,
            issue=issue,
            settings=settings,
            error_msg=f"Rescope provider '{provider.name}' failed: {exc}",
        )

    audit.record_role_event(
        run_id=run_id,
        role=RoleName.RESCOPER,
        model=f"{result.provider}/{result.model} ({result.effort})",
        iteration=iteration,
        decision=plan.decision,
        usage=result.usage,
        transcript=[{"role": "assistant", "content": result.raw_stdout[:20000]}],
        structured_output=plan.model_dump(),
    )

    if plan.decision == "keep_as_is":
        github.add_issue_comment(
            issue.number,
            render_rescope_comment(
                parent=issue,
                result=result,
                applied=False,
                created_issues=[],
                rewired_dependents=[],
                scope_issues=list(scope_issues or []),
            ),
        )
        github.set_status_label(issue.number, StatusLabel.NEEDS_HUMAN)
        return RescopeExecutionOutcome(
            executed=True,
            decision="keep_as_is",
            final_status=StatusLabel.NEEDS_HUMAN,
            reason=f"Rescoper declined to split #{issue.number}: {plan.rationale}",
            result=result,
            settings=settings,
        )

    if not settings.auto_apply:
        github.add_issue_comment(
            issue.number,
            render_rescope_comment(
                parent=issue,
                result=result,
                applied=False,
                created_issues=[],
                rewired_dependents=[],
                scope_issues=list(scope_issues or []),
            ),
        )
        github.set_status_label(issue.number, StatusLabel.NEEDS_RESCOPE)
        return RescopeExecutionOutcome(
            executed=True,
            decision="split_proposed",
            final_status=StatusLabel.NEEDS_RESCOPE,
            reason=(
                f"Proposed {len(ordered_children)} atomic child issues for #{issue.number} "
                "(dry-run; set rescope.auto_apply=true or pass --apply to create)."
            ),
            result=result,
            settings=settings,
        )

    # Re-check GitHub right before creating child issues in case another process/instance
    # completed rescoping while our provider was running.
    fresh_before_apply = _fetch_fresh_issue(github, issue)
    already_done_apply, already_reason_apply = _is_issue_already_rescoped(fresh_before_apply)
    if already_done_apply:
        logger.info(
            "Skipping duplicate rescope child creation for #%d: %s",
            issue.number,
            already_reason_apply,
        )
        return RescopeExecutionOutcome(
            executed=False,
            decision="skipped",
            final_status=StatusLabel.TRACKING,
            reason=f"Skipped duplicate rescope of #{issue.number}: {already_reason_apply}.",
            result=result,
            settings=settings,
        )

    # auto_apply=True: create linked sub-issues in topological order and keep the PO's parent
    # issue OPEN and UNMODIFIED (`status:tracking`) until all sub-issues complete.
    from vibefab.router import compute_split_depth

    parent_split_depth = compute_split_depth(
        issue,
        metadata,
        github=github,
        all_issues=open_issues,
    )
    key_to_number: dict[str, int] = {}
    created_issues: list[GitHubIssue] = []
    linked_sub_issues: list[int] = []

    for child in ordered_children:
        resolved_deps: list[int] = []
        # Root children (no sibling depends_on_keys) inherit the parent's prerequisites.
        if not child.depends_on_keys:
            resolved_deps.extend(metadata.depends_on)
        for dep_key in child.depends_on_keys:
            resolved_deps.append(key_to_number[dep_key.strip()])
        resolved_deps.extend(child.depends_on_issues)
        resolved_deps = list(dict.fromkeys(d for d in resolved_deps if d != issue.number))

        child_body = render_child_issue_body(
            issue,
            child,
            resolved_deps,
            parent_split_depth=parent_split_depth,
        )
        child_labels = _inherited_labels(issue, child)
        created = github.create_issue(
            title=child.title,
            body=child_body,
            labels=child_labels,
        )
        key_to_number[child.key.strip()] = created.number
        created_issues.append(created)

        if created.database_id is not None and hasattr(github, "link_sub_issue"):
            try:
                if github.link_sub_issue(issue.number, created.database_id):
                    linked_sub_issues.append(created.number)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Failed to link sub-issue #%d under parent #%d (continuing): %s",
                    created.number,
                    issue.number,
                    exc,
                )

    # Because the parent issue stays OPEN (`status:tracking`) and auto-closes only when all
    # sub-issues complete, downstream PO issues depending on `#{issue.number}` naturally wait
    # without rewriting any PO-authored issue bodies.
    rewired_dependents: list[int] = []

    github.add_issue_comment(
        issue.number,
        render_rescope_comment(
            parent=issue,
            result=result,
            applied=True,
            created_issues=created_issues,
            rewired_dependents=rewired_dependents,
            scope_issues=list(scope_issues or []),
            linked_sub_issues=linked_sub_issues,
        ),
    )
    github.set_status_label(issue.number, StatusLabel.TRACKING)

    child_refs = ", ".join(f"#{c.number}" for c in created_issues)
    return RescopeExecutionOutcome(
        executed=True,
        decision="split_applied",
        final_status=StatusLabel.TRACKING,
        reason=(
            f"Rescoped oversized issue #{issue.number} into {len(created_issues)} linked "
            f"sub-issue(s): {child_refs} (parent kept open as status:tracking)."
        ),
        created_issues=created_issues,
        linked_sub_issues=linked_sub_issues,
        rewired_dependents=rewired_dependents,
        result=result,
        settings=settings,
    )


def _handle_provider_failure(
    *,
    github: GitHubControlPlane,
    issue: GitHubIssue,
    settings: ResolvedRescopeSettings,
    error_msg: str,
) -> RescopeExecutionOutcome:
    target_status = (
        StatusLabel.NEEDS_HUMAN
        if settings.on_provider_error == "needs_human"
        else StatusLabel.NEEDS_RESCOPE
    )
    github.set_status_label(issue.number, target_status)
    return RescopeExecutionOutcome(
        executed=False,
        decision="error",
        final_status=target_status,
        reason=error_msg,
        settings=settings,
    )
