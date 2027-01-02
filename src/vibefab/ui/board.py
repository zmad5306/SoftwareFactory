"""Board, queue, and dependency DAG projection for the VibeFab UI."""

from __future__ import annotations

import re
from typing import Any

from vibefab.audit import AuditStore
from vibefab.github_client import STATUS_COMMENT_MARKERS, _pr_matches_issue
from vibefab.issue_parser import parse_issue_metadata
from vibefab.models import (
    GitHubIssue,
    PullRequestInfo,
    RunSummary,
    StatusLabel,
)
from vibefab.scheduler import build_queue_snapshot

_BLOCKED_REASON_RE = re.compile(
    r"\*\*(?:Blocked Reason|Escalation Diagnostic):\*\*\s*(.+?)(?:\n\*\*|\n_Updated|\Z)",
    re.DOTALL,
)


def _extract_status_label(issue: GitHubIssue) -> str | None:
    status_values = StatusLabel.all_managed_values()
    for lbl in issue.labels:
        if lbl.lower() in status_values:
            return StatusLabel.from_value(lbl).value
    return None


def _find_matching_pr(issue_number: int, open_prs: list[PullRequestInfo]) -> PullRequestInfo | None:
    for pr in open_prs:
        if _pr_matches_issue(pr, issue_number):
            return pr
    return None


def _extract_reason_from_comments(issue: GitHubIssue) -> str:
    for comment in reversed(issue.comments):
        if any(marker in comment.body for marker in STATUS_COMMENT_MARKERS):
            match = _BLOCKED_REASON_RE.search(comment.body)
            if match:
                return " ".join(match.group(1).strip().splitlines()).strip()[:280]
    return ""


def _serialize_pr(pr: PullRequestInfo | None) -> dict[str, Any] | None:
    if pr is None:
        return None
    return {
        "number": pr.number,
        "title": pr.title,
        "head_branch": pr.head_branch,
        "base_branch": pr.base_branch,
        "html_url": pr.html_url,
        "state": pr.state,
        "comment_count": len(pr.comments),
    }


def _serialize_run_brief(run: RunSummary | None) -> dict[str, Any] | None:
    if run is None:
        return None
    return {
        "run_id": run.run_id,
        "final_status": run.final_status.value,
        "is_rework": run.is_rework,
        "rework_cycles": run.rework_cycles,
        "total_tokens": run.usage.total_tokens,
        "cached_tokens": run.usage.cached_tokens,
        "estimated_cost_usd": run.usage.estimated_cost_usd,
        "avg_tokens_per_second": run.throughput.avg_tokens_per_second,
        "max_tokens_per_second": run.throughput.max_tokens_per_second,
        "pr_number": run.pr_number,
        "pr_url": run.pr_url,
        "reason": run.reason,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
    }


def build_board_payload(
    issues: list[GitHubIssue],
    open_prs: list[PullRequestInfo],
    audit: AuditStore,
    target_repo: str | None = None,
) -> dict[str, Any]:
    """Build enriched issue list, queue ordering, dependency DAG edges, and bucket metrics."""
    non_pr_issues = [i for i in issues if not i.is_pull_request]
    issues_by_num = {i.number: i for i in non_pr_issues}
    snapshot = build_queue_snapshot(non_pr_issues, open_prs=open_prs)

    # Scheduling position: changes-requested preempts ready_eligible.
    queue_order: list[int] = [w.issue.number for w in snapshot.changes_requested] + [
        w.issue.number for w in snapshot.ready_eligible
    ]
    queue_pos_map = {num: idx + 1 for idx, num in enumerate(queue_order)}
    waiting_map = {num: deps for num, deps in snapshot.waiting_on_dependencies}

    # Index latest audit run per issue + aggregate spend & throughput for this repository.
    recent_runs = audit.list_runs(limit=100, target_repo=target_repo)
    issue_throughput_map = audit.get_issues_throughput_map(target_repo=target_repo)
    latest_run_by_issue: dict[int, RunSummary] = {}
    for run in recent_runs:
        if run.issue_number not in latest_run_by_issue:
            latest_run_by_issue[run.issue_number] = run

    # Parse metadata once and compute reverse dependency map (dependents).
    from vibefab.rescope.executor import (
        extract_tracked_sub_issues,
        is_parent_acceptance_followup,
        parse_split_from,
    )

    meta_by_num = {i.number: parse_issue_metadata(i) for i in non_pr_issues}
    split_from_by_num: dict[int, int | None] = {
        i.number: parse_split_from(i) for i in non_pr_issues
    }
    followup_by_num: dict[int, bool] = {
        i.number: is_parent_acceptance_followup(i) for i in non_pr_issues
    }
    tracking_set = set(snapshot.tracking)
    tracked_subs_map: dict[int, list[int]] = {}
    for issue in non_pr_issues:
        subs = extract_tracked_sub_issues(issue, non_pr_issues)
        if subs or issue.number in tracking_set:
            tracked_subs_map[issue.number] = subs

    dependents_map: dict[int, list[int]] = {i.number: [] for i in non_pr_issues}
    referenced_closed: set[int] = set()
    for issue in non_pr_issues:
        for dep in meta_by_num[issue.number].depends_on:
            if dep in dependents_map:
                dependents_map[dep].append(issue.number)
            dep_issue = issues_by_num.get(dep)
            if dep_issue is not None and dep_issue.state == "closed":
                referenced_closed.add(dep)

    # First pass: compute raw scheduling bucket for every issue before parent rollup.
    raw_bucket_by_num: dict[int, str] = {}
    included_issues: list[GitHubIssue] = []

    def _is_cancelled_closed_issue(issue: GitHubIssue) -> bool:
        """Return True for closed issues that were cancelled/not-planned/duplicate rather than shipped."""
        if issue.state != "closed":
            return False
        status_label = _extract_status_label(issue)
        if status_label == StatusLabel.DONE.value:
            return False
        if (issue.state_reason or "").strip().lower() in {"not_planned", "duplicate"}:
            return True
        latest_run = latest_run_by_issue.get(issue.number)
        if latest_run is not None:
            if latest_run.final_status == StatusLabel.DONE or latest_run.pr_number is not None:
                return False
            if status_label is None:
                return True
        return status_label in {None, StatusLabel.BACKLOG.value} and latest_run is None

    for issue in sorted(non_pr_issues, key=lambda i: i.number):
        # Include all open issues, plus closed issues that are factory-tracked or referenced as deps.
        # Closed superseded/rescoped parents and cancelled/not-planned duplicates have no shipped PR
        # and no `status:done` — keep them out of the Done column so they do not inflate completed counts.
        if issue.state == "closed":
            if issue.number not in referenced_closed and _is_cancelled_closed_issue(issue):
                continue
            raw_bucket = "done"
        elif issue.number in snapshot.in_progress:
            raw_bucket = "in_progress"
        elif issue.number in snapshot.ready_for_merge:
            raw_bucket = "ready_for_merge"
        elif issue.number in snapshot.blocked or issue.number in snapshot.needs_rescope:
            raw_bucket = "blocked"
        elif issue.number in snapshot.needs_human:
            raw_bucket = "needs_human"
        elif any(w.issue.number == issue.number for w in snapshot.changes_requested):
            raw_bucket = "changes_requested"
        elif any(w.issue.number == issue.number for w in snapshot.ready_eligible):
            raw_bucket = "ready_eligible"
        elif issue.number in waiting_map or issue.number in tracking_set:
            raw_bucket = "waiting_on_dependencies"
        else:
            raw_bucket = "untracked"

        raw_bucket_by_num[issue.number] = raw_bucket
        included_issues.append(issue)

    def _expand_leaf_sub_issues(parent_num: int, direct_subs: list[int]) -> list[int]:
        """Recursively expand nested tracking sub-issues into ordered leaf work items.

        Excludes closed cancelled/not-planned duplicates so they never render green 'done' dots
        or inflate parent completion progress, and guards against malformed split cycles.
        """
        leaves: list[int] = []
        seen_leaves: set[int] = set()
        visited_parents: set[int] = {parent_num}

        def _walk(sub_nums: list[int]) -> None:
            for sub_num in sub_nums:
                sub_issue = issues_by_num.get(sub_num)
                if sub_issue is None or _is_cancelled_closed_issue(sub_issue):
                    continue
                nested_subs = tracked_subs_map.get(sub_num, [])
                if nested_subs and sub_num not in visited_parents:
                    visited_parents.add(sub_num)
                    before_len = len(leaves)
                    _walk(nested_subs)
                    # Only collapse the intermediate node when it has at least one non-cancelled leaf.
                    if len(leaves) > before_len:
                        continue
                if sub_num not in seen_leaves:
                    seen_leaves.add(sub_num)
                    leaves.append(sub_num)

        _walk(direct_subs)
        return leaves

    def _rollup_parent_state(
        parent_num: int,
        tracked_subs: list[int],
    ) -> tuple[str, list[dict[str, Any]], dict[str, int], str]:
        """Compute live rollup bucket, sub-issue summaries, progress counts, and status reason."""
        leaf_subs = _expand_leaf_sub_issues(parent_num, tracked_subs)
        sub_summaries: list[dict[str, Any]] = []
        counts = {
            "done": 0,
            "in_progress": 0,
            "ready_for_merge": 0,
            "changes_requested": 0,
            "blocked": 0,
            "needs_human": 0,
            "ready": 0,
            "waiting": 0,
            "total": 0,
        }
        active_nums: list[int] = []
        human_nums: list[int] = []
        blocked_nums: list[int] = []
        ready_nums: list[int] = []

        for sub_num in leaf_subs:
            sub_issue = issues_by_num.get(sub_num)
            if sub_issue is None:
                continue
            sub_bucket = raw_bucket_by_num.get(
                sub_num, "done" if sub_issue.state == "closed" else "waiting_on_dependencies"
            )
            sub_meta = meta_by_num.get(sub_num)
            sub_pr = _find_matching_pr(sub_num, open_prs)
            sub_summaries.append(
                {
                    "number": sub_issue.number,
                    "title": sub_issue.title,
                    "state": sub_issue.state,
                    "status_label": _extract_status_label(sub_issue),
                    "bucket": sub_bucket,
                    "priority": f"P{sub_meta.priority.value}" if sub_meta else "P2",
                    "existing_pr": _serialize_pr(sub_pr),
                }
            )
            counts["total"] += 1
            if sub_bucket == "done":
                counts["done"] += 1
            elif sub_bucket == "in_progress":
                counts["in_progress"] += 1
                active_nums.append(sub_num)
            elif sub_bucket == "ready_for_merge":
                counts["ready_for_merge"] += 1
                active_nums.append(sub_num)
            elif sub_bucket == "changes_requested":
                counts["changes_requested"] += 1
                active_nums.append(sub_num)
            elif sub_bucket == "needs_human":
                counts["needs_human"] += 1
                human_nums.append(sub_num)
            elif sub_bucket == "blocked":
                counts["blocked"] += 1
                blocked_nums.append(sub_num)
            elif sub_bucket == "ready_eligible":
                counts["ready"] += 1
                ready_nums.append(sub_num)
            else:
                counts["waiting"] += 1

        total = counts["total"]
        done_cnt = counts["done"]

        if parent_num not in tracking_set:
            bucket = raw_bucket_by_num.get(parent_num, "done")
            return bucket, sub_summaries, counts, ""

        if total == 0:
            return "waiting_on_dependencies", sub_summaries, counts, "Tracking linked sub-issues"

        prefix = f"{done_cnt}/{total} sub-issues done"
        if human_nums:
            return (
                "needs_human",
                sub_summaries,
                counts,
                f"{prefix} · {', '.join(f'#{n}' for n in human_nums)} needs human",
            )
        if blocked_nums:
            return (
                "blocked",
                sub_summaries,
                counts,
                f"{prefix} · {', '.join(f'#{n}' for n in blocked_nums)} blocked",
            )
        if active_nums:
            return (
                "in_progress",
                sub_summaries,
                counts,
                f"{prefix} · Running {', '.join(f'#{n}' for n in active_nums)}",
            )
        if done_cnt > 0 and done_cnt < total:
            next_hint = f" · Next #{ready_nums[0]}" if ready_nums else ""
            return "in_progress", sub_summaries, counts, f"{prefix}{next_hint}"
        if ready_nums:
            return (
                "ready_eligible",
                sub_summaries,
                counts,
                f"{prefix} · Ready to start #{ready_nums[0]}",
            )
        return "waiting_on_dependencies", sub_summaries, counts, prefix

    bucket_counts: dict[str, int] = {
        "changes_requested": 0,
        "ready_eligible": 0,
        "waiting_on_dependencies": 0,
        "in_progress": 0,
        "ready_for_merge": 0,
        "blocked": 0,
        "needs_human": 0,
        "done": 0,
        "untracked": 0,
    }

    enriched_issues: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    included_numbers: set[int] = set()

    for issue in included_issues:
        meta = meta_by_num[issue.number]
        status_label = _extract_status_label(issue)
        tracked_subs = tracked_subs_map.get(issue.number, [])
        sub_summaries: list[dict[str, Any]] = []
        sub_progress: dict[str, int] | None = None
        rollup_reason = ""

        if tracked_subs or issue.number in tracking_set:
            bucket, sub_summaries, sub_progress, rollup_reason = _rollup_parent_state(
                issue.number, tracked_subs
            )
            if not sub_summaries:
                sub_progress = None
        else:
            bucket = raw_bucket_by_num[issue.number]

        bucket_counts[bucket] += 1
        included_numbers.add(issue.number)

        # Keep external PO `depends_on` clean (never pollute a parent story's DAG dependencies
        # with its internal sub-issues, so parent stories stay at their true business-DAG layer).
        unmet: list[int] = []
        for dep in meta.depends_on:
            dep_issue = issues_by_num.get(dep)
            if dep_issue is None or dep_issue.state != "closed":
                unmet.append(dep)

        latest_run = latest_run_by_issue.get(issue.number)
        pr = _find_matching_pr(issue.number, open_prs)
        reason = ""
        if rollup_reason:
            reason = rollup_reason
        elif bucket in {"blocked", "needs_human"}:
            reason = _extract_reason_from_comments(issue) or (
                latest_run.reason if latest_run is not None else ""
            )
        elif bucket == "waiting_on_dependencies":
            reason = "Waiting on " + ", ".join(f"#{d}" for d in unmet)

        enriched_issues.append(
            {
                "number": issue.number,
                "title": issue.title,
                "state": issue.state,
                "labels": issue.labels,
                "status_label": status_label,
                "bucket": bucket,
                "priority": f"P{meta.priority.value}",
                "priority_rank": meta.priority.value,
                "queue_position": queue_pos_map.get(issue.number),
                "depends_on": meta.depends_on,
                "unmet_dependencies": unmet,
                "dependents": sorted(dependents_map.get(issue.number, [])),
                "split_from": split_from_by_num.get(issue.number),
                "is_parent_acceptance_followup": followup_by_num.get(issue.number, False),
                "sub_issues": sub_summaries,
                "sub_issue_progress": sub_progress,
                "acceptance_criteria_count": len(meta.acceptance_criteria),
                "uat_overrides": meta.uat.model_dump() if meta.uat.has_overrides else None,
                "html_url": issue.html_url,
                "existing_pr": _serialize_pr(pr),
                "reason": reason,
                "latest_run": _serialize_run_brief(latest_run),
                "throughput": issue_throughput_map.get(issue.number),
            }
        )

    for item in enriched_issues:
        target = item["number"]
        for dep in item["depends_on"]:
            if dep in included_numbers:
                dep_issue = issues_by_num.get(dep)
                edges.append(
                    {
                        "from": dep,
                        "to": target,
                        "satisfied": dep_issue is not None and dep_issue.state == "closed",
                    }
                )

    total_tokens = sum(r.usage.total_tokens for r in recent_runs)
    total_cost = round(sum(r.usage.estimated_cost_usd for r in recent_runs), 4)
    recent_throughput = AuditStore.aggregate_throughput(recent_runs)

    return {
        "issues": enriched_issues,
        "edges": edges,
        "queue_order": queue_order,
        "counts": bucket_counts,
        "totals": {
            "open_issues": sum(1 for i in enriched_issues if i["state"] == "open"),
            "eligible_count": len(queue_order),
            "blocked_or_human": bucket_counts["blocked"] + bucket_counts["needs_human"],
            "waiting_on_deps": bucket_counts["waiting_on_dependencies"],
            "recent_runs": len(recent_runs),
            "total_tokens": total_tokens,
            "total_cost_usd": total_cost,
            "avg_tokens_per_second": (
                recent_throughput["avg_tokens_per_second"] if recent_throughput else 0.0
            ),
            "max_tokens_per_second": (
                recent_throughput["max_tokens_per_second"] if recent_throughput else 0.0
            ),
        },
    }


def build_issue_detail_payload(
    issue: GitHubIssue,
    all_issues: list[GitHubIssue],
    open_prs: list[PullRequestInfo],
    audit: AuditStore,
    target_repo: str | None = None,
) -> dict[str, Any]:
    """Return full issue detail including body, AC, comments, dependency objects, PR, and runs."""
    meta = parse_issue_metadata(issue)
    issues_by_num = {i.number: i for i in all_issues if not i.is_pull_request}
    pr = _find_matching_pr(issue.number, open_prs)
    runs = audit.list_runs_for_issue(issue.number, limit=20, target_repo=target_repo)

    deps_detail = []
    for dep_num in meta.depends_on:
        dep_issue = issues_by_num.get(dep_num)
        deps_detail.append(
            {
                "number": dep_num,
                "title": dep_issue.title if dep_issue else f"Issue #{dep_num}",
                "state": dep_issue.state if dep_issue else "unknown",
                "status_label": _extract_status_label(dep_issue) if dep_issue else None,
                "satisfied": dep_issue is not None and dep_issue.state == "closed",
            }
        )

    dependents_detail = []
    for candidate in sorted(issues_by_num.values(), key=lambda x: x.number):
        if candidate.number == issue.number:
            continue
        c_meta = parse_issue_metadata(candidate)
        if issue.number in c_meta.depends_on:
            dependents_detail.append(
                {
                    "number": candidate.number,
                    "title": candidate.title,
                    "state": candidate.state,
                    "status_label": _extract_status_label(candidate),
                }
            )

    comments = [
        {
            "id": c.id,
            "author": c.author,
            "body": c.body,
            "created_at": c.created_at,
            "is_factory_status": any(marker in c.body for marker in STATUS_COMMENT_MARKERS),
        }
        for c in issue.comments
    ]

    pr_payload: dict[str, Any] | None = None
    if pr is not None:
        pr_payload = {
            "number": pr.number,
            "title": pr.title,
            "body": pr.body,
            "head_branch": pr.head_branch,
            "base_branch": pr.base_branch,
            "html_url": pr.html_url,
            "state": pr.state,
            "comments": [
                {
                    "id": c.id,
                    "author": c.author,
                    "body": c.body,
                    "created_at": c.created_at,
                }
                for c in pr.comments
            ],
        }

    serialized_runs: list[dict[str, Any]] = []
    latest_ui_verification: dict[str, Any] | None = None
    for run in runs:
        run_dict = run.model_dump()
        has_ui = audit.has_ui_verification_artifact(run.run_id)
        run_dict["has_ui_verification"] = has_ui
        serialized_runs.append(run_dict)
        if has_ui and latest_ui_verification is None:
            report = audit.get_ui_verification_artifact(run.run_id)
            if report is not None:
                enriched = dict(report)
                enriched["run_id"] = run.run_id
                shots: list[dict[str, Any]] = []
                for item in report.get("screenshots") or []:
                    if not isinstance(item, dict):
                        continue
                    fname = str(item.get("filename") or "").strip()
                    s_entry = dict(item)
                    if fname:
                        s_entry["url"] = f"/api/runs/{run.run_id}/ui-verification/screenshots/{fname}"
                    shots.append(s_entry)
                enriched["screenshots"] = shots
                latest_ui_verification = enriched

    return {
        "number": issue.number,
        "title": issue.title,
        "body": issue.body,
        "state": issue.state,
        "labels": issue.labels,
        "status_label": _extract_status_label(issue),
        "priority": f"P{meta.priority.value}",
        "html_url": issue.html_url,
        "acceptance_criteria": meta.acceptance_criteria,
        "uat_overrides": meta.uat.model_dump() if meta.uat.has_overrides else None,
        "dependencies": deps_detail,
        "dependents": dependents_detail,
        "comments": comments,
        "existing_pr": pr_payload,
        "latest_ui_verification": latest_ui_verification,
        "throughput": audit.get_issue_throughput(issue.number, target_repo=target_repo),
        "runs": serialized_runs,
    }
