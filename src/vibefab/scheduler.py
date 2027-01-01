"""Deterministic priority, story-affinity, and dependency DAG scheduler for GitHub issues."""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import Literal

from pydantic import BaseModel, Field

from vibefab.github_client import _pr_matches_issue
from vibefab.issue_parser import parse_issue_metadata
from vibefab.models import (
    GitHubIssue,
    ParsedIssueMetadata,
    PullRequestInfo,
    ScheduledWorkItem,
    StatusLabel,
)

_SPLIT_FROM_BODY_RE = re.compile(
    r"(?im)^[\t >*-]*(?:split[ _-]?from|parent[ _-]?story)\s*:\s*#?(\d+)\b"
)
_PARENT_EPIC_BODY_RE = re.compile(r"(?im)Parent\s+Epic\s*:\s*#?(\d+)\b")


def _parse_optional_issue_num(raw: object) -> int | None:
    if isinstance(raw, int) and raw > 0:
        return raw
    if isinstance(raw, str):
        m = re.search(r"#?(\d+)", raw.strip())
        if m:
            val = int(m.group(1))
            return val if val > 0 else None
    return None


def extract_story_lineage(
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata | None = None,
) -> tuple[int | None, int | None]:
    """Return `(parent_story, parent_epic)` for `issue`.

    - `parent_story`: parent issue number from `split_from` metadata or body (`Split from: #N`).
    - `parent_epic`: epic issue number from `parent_epic` metadata or body (`Parent Epic: #N`).
    """
    meta = metadata or parse_issue_metadata(issue)
    parent_story = _parse_optional_issue_num(meta.extra.get("split_from"))
    if parent_story is None:
        m_split = _SPLIT_FROM_BODY_RE.search(issue.body or "")
        if m_split:
            parent_story = int(m_split.group(1))
    if parent_story == issue.number:
        parent_story = None

    parent_epic = _parse_optional_issue_num(meta.extra.get("parent_epic"))
    if parent_epic is None:
        m_epic = _PARENT_EPIC_BODY_RE.search(issue.body or "")
        if m_epic:
            parent_epic = int(m_epic.group(1))
    if parent_epic == issue.number:
        parent_epic = None

    return parent_story, parent_epic


WorkCandidateKind = Literal["rework", "merge", "rescope", "ready", "resolve_block"]


class ScheduledCandidate(BaseModel):
    """A single schedulable dispatch candidate selected for execution."""

    kind: WorkCandidateKind
    issue_number: int
    work_item: ScheduledWorkItem | None = None
    parent_story: int | None = None
    parent_epic: int | None = None
    story_affinity_tier: int = 3
    unblock_fanout: int = 0
    requires_local_llm: bool = True


class QueueSnapshot(BaseModel):
    """Structured snapshot of the GitHub issue queue for CLI status reporting."""

    changes_requested: list[ScheduledWorkItem] = Field(default_factory=list)
    ready_eligible: list[ScheduledWorkItem] = Field(default_factory=list)
    waiting_on_dependencies: list[tuple[int, list[int]]] = Field(default_factory=list)
    in_progress: list[int] = Field(default_factory=list)
    ready_for_merge: list[int] = Field(default_factory=list)
    blocked: list[int] = Field(default_factory=list)
    needs_rescope: list[int] = Field(default_factory=list)
    tracking: list[int] = Field(default_factory=list)
    needs_human: list[int] = Field(default_factory=list)
    active_parent_stories: list[int] = Field(default_factory=list)
    partial_parent_stories: list[int] = Field(default_factory=list)

    @property
    def ready_for_uat(self) -> list[int]:
        """Legacy alias for ready_for_merge."""
        return self.ready_for_merge


def _find_matching_pr(issue_number: int, open_prs: list[PullRequestInfo]) -> PullRequestInfo | None:
    for pr in open_prs:
        if _pr_matches_issue(pr, issue_number):
            return pr
    return None


def _unmet_dependencies(
    depends_on: list[int],
    issues_by_number: dict[int, GitHubIssue],
) -> list[int]:
    unmet: list[int] = []
    for dep_num in depends_on:
        dep_issue = issues_by_number.get(dep_num)
        if dep_issue is None or dep_issue.state != "closed":
            unmet.append(dep_num)
    return unmet


def _compute_lineage_and_fanout(
    issues: list[GitHubIssue],
    in_flight_set: set[int],
) -> tuple[
    dict[int, tuple[int | None, int | None]],
    set[int],
    set[int],
    set[int],
    dict[int, int],
]:
    """Compute story/epic lineage, active/partial story sets, and downstream unblock fan-out."""
    lineage: dict[int, tuple[int | None, int | None]] = {}
    active_stories: set[int] = set()
    partial_stories: set[int] = set()
    active_or_partial_epics: set[int] = set()
    fanout: dict[int, int] = {}

    for issue in issues:
        if issue.is_pull_request:
            continue
        meta = parse_issue_metadata(issue)
        parent_story, parent_epic = extract_story_lineage(issue, meta)
        lineage[issue.number] = (parent_story, parent_epic)

        is_active = issue.number in in_flight_set or (
            issue.state == "open" and issue.has_label(StatusLabel.IN_PROGRESS.value)
        )
        is_completed_or_merging = (
            issue.state == "closed"
            or issue.has_label(StatusLabel.DONE.value)
            or any(StatusLabel.is_ready_for_merge(lbl) for lbl in issue.labels)
        )

        if parent_story is not None:
            if is_active:
                active_stories.add(parent_story)
            elif is_completed_or_merging:
                partial_stories.add(parent_story)

        if parent_epic is not None and (is_active or is_completed_or_merging):
            active_or_partial_epics.add(parent_epic)

        if issue.state == "open":
            for dep in meta.depends_on:
                fanout[dep] = fanout.get(dep, 0) + 1

    # Stories that are already active don't also need to sit in partial_stories.
    partial_stories -= active_stories
    return lineage, active_stories, partial_stories, active_or_partial_epics, fanout


def _affinity_tier(
    parent_story: int | None,
    parent_epic: int | None,
    *,
    active_stories: set[int],
    partial_stories: set[int],
    active_or_partial_epics: set[int],
    story_affinity: bool,
) -> int:
    """Return story-affinity tier (lower is higher priority):

    - 0: Unblocked sibling of an actively running parent story (`split_from`).
    - 1: Unblocked sibling of a partially completed parent story (finish started stories first).
    - 2: Belongs to an active or partially completed Parent Epic.
    - 3: New / standalone story.
    """
    if not story_affinity:
        return 3
    if parent_story is not None:
        if parent_story in active_stories:
            return 0
        if parent_story in partial_stories:
            return 1
    if parent_epic is not None and parent_epic in active_or_partial_epics:
        return 2
    return 3


def build_queue_snapshot(
    issues: list[GitHubIssue],
    open_prs: list[PullRequestInfo] | None = None,
    *,
    in_flight_issues: Collection[int] = (),
    story_affinity: bool = True,
) -> QueueSnapshot:
    """Categorize open issues into scheduling buckets and sort eligible work deterministically."""
    prs = open_prs or []
    in_flight_set = {int(n) for n in in_flight_issues}
    issues_by_number = {issue.number: issue for issue in issues}
    (
        lineage,
        active_stories,
        partial_stories,
        active_or_partial_epics,
        fanout,
    ) = _compute_lineage_and_fanout(issues, in_flight_set)

    snapshot = QueueSnapshot(
        active_parent_stories=sorted(active_stories),
        partial_parent_stories=sorted(partial_stories),
    )

    for issue in issues:
        if issue.state != "open" or issue.is_pull_request:
            continue

        if issue.number in in_flight_set or issue.has_label(StatusLabel.IN_PROGRESS.value):
            snapshot.in_progress.append(issue.number)
            continue
        if any(StatusLabel.is_ready_for_merge(lbl) for lbl in issue.labels):
            snapshot.ready_for_merge.append(issue.number)
            continue
        if issue.has_label(StatusLabel.BLOCKED.value):
            snapshot.blocked.append(issue.number)
            continue
        if issue.has_label(StatusLabel.NEEDS_RESCOPE.value):
            snapshot.needs_rescope.append(issue.number)
            continue
        if issue.has_label(StatusLabel.TRACKING.value):
            snapshot.tracking.append(issue.number)
            continue
        if issue.has_label(StatusLabel.NEEDS_HUMAN.value):
            snapshot.needs_human.append(issue.number)
            continue
        if issue.has_label(StatusLabel.BACKLOG.value):
            continue

        meta = parse_issue_metadata(issue)

        if issue.has_label(StatusLabel.CHANGES_REQUESTED.value):
            snapshot.changes_requested.append(
                ScheduledWorkItem(
                    issue=issue,
                    metadata=meta,
                    is_rework=True,
                    existing_pr=_find_matching_pr(issue.number, prs),
                )
            )
            continue

        if issue.has_label(StatusLabel.READY.value):
            unmet = _unmet_dependencies(meta.depends_on, issues_by_number)
            if unmet:
                snapshot.waiting_on_dependencies.append((issue.number, unmet))
            else:
                snapshot.ready_eligible.append(
                    ScheduledWorkItem(
                        issue=issue,
                        metadata=meta,
                        is_rework=False,
                        existing_pr=_find_matching_pr(issue.number, prs),
                    )
                )

    def _work_sort_key(w: ScheduledWorkItem) -> tuple[int, int, int, int]:
        p_story, p_epic = lineage.get(w.issue.number, (None, None))
        tier = _affinity_tier(
            p_story,
            p_epic,
            active_stories=active_stories,
            partial_stories=partial_stories,
            active_or_partial_epics=active_or_partial_epics,
            story_affinity=story_affinity,
        )
        return (
            tier,
            w.metadata.priority.value,
            -fanout.get(w.issue.number, 0),
            w.issue.number,
        )

    def _issue_num_sort_key(issue_num: int) -> tuple[int, int, int]:
        p_story, p_epic = lineage.get(issue_num, (None, None))
        tier = _affinity_tier(
            p_story,
            p_epic,
            active_stories=active_stories,
            partial_stories=partial_stories,
            active_or_partial_epics=active_or_partial_epics,
            story_affinity=story_affinity,
        )
        return (tier, -fanout.get(issue_num, 0), issue_num)

    snapshot.changes_requested.sort(key=_work_sort_key)
    snapshot.ready_eligible.sort(key=_work_sort_key)
    snapshot.waiting_on_dependencies.sort(key=lambda pair: pair[0])
    snapshot.in_progress.sort()
    snapshot.ready_for_merge.sort(key=_issue_num_sort_key)
    snapshot.blocked.sort()
    snapshot.needs_rescope.sort(key=_issue_num_sort_key)
    snapshot.tracking.sort()
    snapshot.needs_human.sort()
    return snapshot


def validate_direct_run_eligibility(
    issue: GitHubIssue,
    *,
    allow_unready: bool = False,
) -> None:
    """Validate whether an issue may be dispatched directly via ``run_issue``.

    Blocks pull requests, closed issues, ``status:backlog`` stories, and unlabeled
    (untracked) open issues by default. Backlog and unlabeled issues require
    ``allow_unready=True`` to override. Preserves valid ready (including waiting
    on dependencies), rework (``status:changes-requested``), and retry flows.
    """
    if issue.is_pull_request:
        raise ValueError(f"#{issue.number} is a pull request, not an issue.")
    if issue.state != "open":
        raise ValueError(f"Issue #{issue.number} is {issue.state} and cannot be run.")
    if allow_unready:
        return

    if issue.has_label(StatusLabel.BACKLOG.value):
        raise ValueError(
            f"Issue #{issue.number} is labeled '{StatusLabel.BACKLOG.value}' and is not ready "
            "for implementation. Replace 'status:backlog' with 'status:ready' (or click "
            "Mark ready in the UI) before running, or pass --allow-unready to override."
        )
    if issue.has_label(StatusLabel.TRACKING.value):
        raise ValueError(
            f"Issue #{issue.number} is labeled '{StatusLabel.TRACKING.value}' and tracks "
            "linked sub-issues. Run its sub-issues instead (this parent will auto-close once "
            "all sub-issues complete), or pass --allow-unready to override."
        )

    managed_values = StatusLabel.all_managed_values()
    if not any(lbl.lower() in managed_values for lbl in issue.labels):
        raise ValueError(
            f"Issue #{issue.number} has no factory status label and is not ready for "
            "implementation. Add 'status:ready' (or click Mark ready in the UI) before "
            "running, or pass --allow-unready to override."
        )


def select_next_work_item(
    issues: list[GitHubIssue],
    open_prs: list[PullRequestInfo] | None = None,
    *,
    in_flight_issues: Collection[int] = (),
    story_affinity: bool = True,
) -> ScheduledWorkItem | None:
    """Pick the highest-priority eligible issue; changes-requested always preempts ready."""
    snapshot = build_queue_snapshot(
        issues,
        open_prs=open_prs,
        in_flight_issues=in_flight_issues,
        story_affinity=story_affinity,
    )
    if snapshot.changes_requested:
        return snapshot.changes_requested[0]
    if snapshot.ready_eligible:
        return snapshot.ready_eligible[0]
    return None


def select_next_work_items(
    issues: list[GitHubIssue],
    open_prs: list[PullRequestInfo] | None = None,
    *,
    in_flight_issues: Collection[int] = (),
    max_items: int = 1,
    include_merge: bool = False,
    include_rescope: bool = False,
    include_block_resolver: bool = False,
    eligible_resolve_block_issues: Collection[int] | None = None,
    allow_local_llm: bool = True,
    allow_non_gpu: bool = True,
    max_local_llm_items: int | None = None,
    story_affinity: bool = True,
) -> list[ScheduledCandidate]:
    """Select up to `max_items` schedulable candidates in deterministic precedence order.

    Precedence:
    1. `rework` (`status:changes-requested`) — requires local LLM
    2. `merge` (`status:ready-for-merge` with open PR, when `include_merge=True`) — non-GPU
    3. `rescope` (`status:needs-rescope`, when `include_rescope=True`) — non-GPU
    4. `ready` (`status:ready` with all dependencies closed) — requires local LLM
    5. `resolve_block` (`status:blocked` / `status:needs-human`, when `include_block_resolver=True`) — non-GPU

    Within each bucket, story-affinity ordering moves active and partially completed
    user stories forward first before spilling over to the next unblocked story.
    """
    if max_items <= 0 or (not allow_local_llm and not allow_non_gpu):
        return []

    prs = open_prs or []
    in_flight_set = {int(n) for n in in_flight_issues}
    snapshot = build_queue_snapshot(
        issues,
        open_prs=prs,
        in_flight_issues=in_flight_set,
        story_affinity=story_affinity,
    )
    (
        lineage,
        active_stories,
        partial_stories,
        active_or_partial_epics,
        fanout,
    ) = _compute_lineage_and_fanout(issues, in_flight_set)

    selected: list[ScheduledCandidate] = []
    seen_issues: set[int] = set(in_flight_set)
    local_count = 0
    local_cap = max_local_llm_items if max_local_llm_items is not None else max_items

    def _can_take_local() -> bool:
        return allow_local_llm and local_count < local_cap and len(selected) < max_items

    def _can_take_non_gpu() -> bool:
        return allow_non_gpu and len(selected) < max_items

    def _make_candidate(
        kind: WorkCandidateKind,
        issue_num: int,
        work_item: ScheduledWorkItem | None,
        requires_local: bool,
    ) -> ScheduledCandidate:
        p_story, p_epic = lineage.get(issue_num, (None, None))
        return ScheduledCandidate(
            kind=kind,
            issue_number=issue_num,
            work_item=work_item,
            parent_story=p_story,
            parent_epic=p_epic,
            story_affinity_tier=_affinity_tier(
                p_story,
                p_epic,
                active_stories=active_stories,
                partial_stories=partial_stories,
                active_or_partial_epics=active_or_partial_epics,
                story_affinity=story_affinity,
            ),
            unblock_fanout=fanout.get(issue_num, 0),
            requires_local_llm=requires_local,
        )

    # 1. Rework (changes-requested)
    for work in snapshot.changes_requested:
        if not _can_take_local():
            break
        if work.issue.number in seen_issues:
            continue
        seen_issues.add(work.issue.number)
        selected.append(_make_candidate("rework", work.issue.number, work, True))
        local_count += 1

    # 2. Merge gate (ready-for-merge with matching open PR) — non-GPU / Frontier or deterministic
    if include_merge:
        for issue_num in snapshot.ready_for_merge:
            if not _can_take_non_gpu():
                break
            if issue_num in seen_issues:
                continue
            if _find_matching_pr(issue_num, prs) is None:
                continue
            seen_issues.add(issue_num)
            selected.append(_make_candidate("merge", issue_num, None, False))

    # 3. Rescope (needs-rescope) — non-GPU / Frontier
    if include_rescope:
        for issue_num in snapshot.needs_rescope:
            if not _can_take_non_gpu():
                break
            if issue_num in seen_issues:
                continue
            seen_issues.add(issue_num)
            selected.append(_make_candidate("rescope", issue_num, None, False))

    # 4. Ready eligible — dynamically promote newly selected parent stories so a multi-item
    # batch fills remaining unblocked siblings of the story it just picked first!
    remaining_ready = [w for w in snapshot.ready_eligible if w.issue.number not in seen_issues]
    dynamic_active_stories = set(active_stories)
    for cand in selected:
        if cand.parent_story is not None:
            dynamic_active_stories.add(cand.parent_story)

    while remaining_ready and _can_take_local():
        if story_affinity and dynamic_active_stories != active_stories:
            remaining_ready.sort(
                key=lambda w: (
                    _affinity_tier(
                        *lineage.get(w.issue.number, (None, None)),
                        active_stories=dynamic_active_stories,
                        partial_stories=partial_stories - dynamic_active_stories,
                        active_or_partial_epics=active_or_partial_epics,
                        story_affinity=True,
                    ),
                    w.metadata.priority.value,
                    -fanout.get(w.issue.number, 0),
                    w.issue.number,
                )
            )
        work = remaining_ready.pop(0)
        if work.issue.number in seen_issues:
            continue
        seen_issues.add(work.issue.number)
        cand = _make_candidate("ready", work.issue.number, work, True)
        selected.append(cand)
        local_count += 1
        if cand.parent_story is not None:
            dynamic_active_stories.add(cand.parent_story)

    # 5. Frontier Block Resolver (status:blocked then status:needs-human) — non-GPU / Frontier
    if include_block_resolver:
        allowed_set = (
            {int(n) for n in eligible_resolve_block_issues}
            if eligible_resolve_block_issues is not None
            else None
        )
        for issue_num in [*snapshot.blocked, *snapshot.needs_human]:
            if not _can_take_non_gpu():
                break
            if issue_num in seen_issues:
                continue
            if allowed_set is not None and issue_num not in allowed_set:
                continue
            seen_issues.add(issue_num)
            selected.append(_make_candidate("resolve_block", issue_num, None, False))

    return selected
