"""Zero-token systemic Factory Health & Bug Watch analyzer over recent AuditStore runs.

Designed for active VibeFab development: automatically detects recurring harness bugs,
wasted rework loops, sandbox/toolchain failures, and token-burn patterns across recent runs
so the operator does not have to dig through raw logs to spot factory-level defects.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from vibefab.models import RunSummary, StatusLabel


class FactoryHealthAlert(BaseModel):
    """Actionable systemic factory alert surfaced in the UI."""

    id: str
    severity: Literal["warning", "critical"]
    category: Literal["factory_bug", "efficiency", "infra", "sandbox_tooling"]
    title: str
    plain_english_summary: str
    suggested_fix: str
    occurrences: int = 1
    affected_issues: list[int] = Field(default_factory=list)
    run_ids: list[str] = Field(default_factory=list)
    missing_items: list[str] = Field(default_factory=list)
    pr_number: int | None = None
    pr_url: str = ""
    action_kind: Literal["", "open_pr", "resolve_block"] = ""


class FactoryHealthReport(BaseModel):
    """Overall 0-token health snapshot of recent factory runs."""

    status: Literal["healthy", "warning", "critical"] = "healthy"
    summary: str = "Factory is running cleanly with no systemic issues detected."
    analyzed_runs: int = 0
    alerts: list[FactoryHealthAlert] = Field(default_factory=list)


_SAFETY_RE = re.compile(r"SAFETY_ERROR:|outside (?:the )?(?:worktree|workspace)", re.I)
_TOOLCHAIN_RE = re.compile(r"Environment toolchain preflight failed|not found on PATH", re.I)
_JSON_FAIL_RE = re.compile(r"(?:failed to parse .* json|json[_ ]repair|validation error for |did not match schema)", re.I)
_TRACEBACK_RE = re.compile(r"(?:Traceback \(most recent call last\)|AttributeError:|TypeError:|KeyError:|\[Factory Bug\])", re.I)
_ZERO_EDIT_RE = re.compile(r"zero file modifications|made zero edits", re.I)
_MERGE_CAP_RE = re.compile(r"Exceeded max external UAT rework rounds", re.I)
_PROVIDER_ERR_RE = re.compile(r"(?:Merge gate provider .* failed|Frontier .* failed|Fallback unblock .* failed|429|rate[ _-]?limit)", re.I)
_SANDBOX_TOOLING_GAP_RE = re.compile(
    r"(?:\[Sandbox Tooling Gap\]|sandbox[ _]tooling[ _]gap|propose_sandbox_fix_pr|"
    r"vibefab/sandbox-fix-|sandbox fix PR|"
    r"error\[E0463\].{0,200}?(?:rustup target add|target may not be installed)|"
    r"missing (?:rust target|pkg-config|c header|native linker library|build/codegen cli tool) .* in sandbox container)",
    re.I | re.DOTALL,
)
_SANDBOX_MISSING_ITEM_RE = re.compile(
    r"(?:is missing\s+`([^`]+)`|rustup\s+target\s+add\s+([A-Za-z0-9_.-]+))",
    re.I,
)
_PR_URL_RE = re.compile(r"https?://[^\s)>]+/pull/(\d+)")


def _is_sandbox_tooling_gap_run(run: RunSummary) -> bool:
    if run.sandbox_tooling_gaps:
        return True
    return bool(_SANDBOX_TOOLING_GAP_RE.search(run.reason or ""))


def _extract_sandbox_gap_details(
    hits: list[RunSummary],
) -> tuple[list[str], int | None, str]:
    """Extract unique missing items and latest auto-opened sandbox fix PR `(pr_number, pr_url)`."""
    missing_items: list[str] = []
    seen_items: set[str] = set()
    pr_number: int | None = None
    pr_url = ""

    def _add_item(raw: str) -> None:
        cleaned = (raw or "").strip()
        if cleaned and cleaned.lower() not in seen_items:
            seen_items.add(cleaned.lower())
            missing_items.append(cleaned)

    for run in hits:
        for gap in run.sandbox_tooling_gaps:
            if not isinstance(gap, dict):
                continue
            _add_item(str(gap.get("missing_item") or ""))
            if not pr_url:
                g_url = str(gap.get("pr_url") or "").strip()
                g_num = gap.get("pr_number")
                if g_url:
                    pr_url = g_url
                    pr_number = int(g_num) if isinstance(g_num, int) else None
        reason = run.reason or ""
        for m in _SANDBOX_MISSING_ITEM_RE.finditer(reason):
            val = next((g for g in m.groups() if g and g.strip()), "")
            _add_item(val)
        if not pr_url:
            if (
                run.pr_url
                and (
                    "sandbox fix pr" in reason.lower()
                    or "vibefab/sandbox-fix-" in reason.lower()
                    or "linked existing prerequisite" in reason.lower()
                )
            ):
                pr_url = run.pr_url.strip()
                pr_number = run.pr_number
            else:
                m_pr = _PR_URL_RE.search(reason)
                if m_pr:
                    pr_url = m_pr.group(0).rstrip(".,;)")
                    pr_number = int(m_pr.group(1))

    return missing_items, pr_number, pr_url


def _run_uncached_tokens(run: RunSummary) -> int:
    u = run.usage
    return max(0, int(u.prompt_tokens) - int(u.cached_tokens)) + int(u.completion_tokens)


def _effective_dismiss_cutoff(
    alert_id: str,
    dismissed_before: dict[str, str] | None,
) -> str:
    if not dismissed_before:
        return ""
    cutoffs = [
        str(v).strip()
        for k in ("all", alert_id)
        if (v := dismissed_before.get(k))
    ]
    return max(cutoffs) if cutoffs else ""


def _filter_undismissed(
    runs: list[RunSummary],
    alert_id: str,
    dismissed_before: dict[str, str] | None,
) -> list[RunSummary]:
    cutoff = _effective_dismiss_cutoff(alert_id, dismissed_before)
    if not cutoff:
        return runs
    return [r for r in runs if (r.finished_at or "").strip() > cutoff]


def analyze_factory_health(
    runs: list[RunSummary],
    *,
    window: int = 20,
    dismissed_before: dict[str, str] | None = None,
) -> FactoryHealthReport:
    """Scan the most recent `window` completed runs for systemic factory bugs & waste patterns.

    When `dismissed_before` maps an alert ID (or `"all"`) to a UTC ISO timestamp, runs finished
    at or before that timestamp are excluded for that alert so resolved alerts stay cleared while
    any future recurrence automatically re-triggers.
    """
    completed = [r for r in runs if (r.finished_at or "").strip()][:window]
    if not completed:
        return FactoryHealthReport(
            status="healthy",
            summary="No completed runs yet.",
            analyzed_runs=0,
            alerts=[],
        )

    alerts: list[FactoryHealthAlert] = []

    def _collect(alert_id: str, predicate: Any) -> list[RunSummary]:
        eligible = _filter_undismissed(completed, alert_id, dismissed_before)
        return [r for r in eligible if predicate(r)]

    # 1. Suspected factory / harness bugs (sandbox safety, host toolchain, JSON parse, tracebacks)
    # Explicitly exclude target-repo custom sandbox Dockerfile tooling gaps so missing repo
    # packages/targets never falsely alarm as VibeFab harness bugs.
    harness_hits = _collect(
        "suspected_factory_bug",
        lambda r: (
            not _is_sandbox_tooling_gap_run(r)
            and bool(
                _SAFETY_RE.search(r.reason or "")
                or _TOOLCHAIN_RE.search(r.reason or "")
                or _JSON_FAIL_RE.search(r.reason or "")
                or _TRACEBACK_RE.search(r.reason or "")
            )
        ),
    )
    if harness_hits:
        issues = sorted({r.issue_number for r in harness_hits})
        alerts.append(
            FactoryHealthAlert(
                id="suspected_factory_bug",
                severity="critical",
                category="factory_bug",
                title=f"Suspected factory bug ({len(harness_hits)} recent run{'s' if len(harness_hits) != 1 else ''})",
                plain_english_summary=(
                    f"{len(harness_hits)} recent run(s) failed due to an internal harness, sandbox, "
                    "toolchain, or structured-output error rather than a product bug."
                ),
                suggested_fix=(
                    "Inspect the flagged run reason(s) and fix the VibeFab harness before re-running "
                    "more issues."
                ),
                occurrences=len(harness_hits),
                affected_issues=issues,
                run_ids=[r.run_id for r in harness_hits[:5]],
            )
        )

    # 1b. Target-repo sandbox Dockerfile tooling gaps (distinct from VibeFab harness bugs)
    sandbox_gap_hits = _collect(
        "sandbox_tooling_gap",
        _is_sandbox_tooling_gap_run,
    )
    if sandbox_gap_hits:
        issues = sorted({r.issue_number for r in sandbox_gap_hits})
        missing_items, gap_pr_number, gap_pr_url = _extract_sandbox_gap_details(sandbox_gap_hits)
        items_label = ", ".join(missing_items[:3])
        if len(missing_items) > 3:
            items_label += f" (+{len(missing_items) - 3} more)"
        title = (
            f"Sandbox Dockerfile tooling gap (missing {items_label})"
            if items_label
            else f"Sandbox Dockerfile tooling gap ({len(sandbox_gap_hits)} recent run{'s' if len(sandbox_gap_hits) != 1 else ''})"
        )
        issue_refs = ", ".join(f"#{n}" for n in issues[:5])
        if gap_pr_url:
            pr_label = f"PR #{gap_pr_number}" if gap_pr_number is not None else "the sandbox fix PR"
            plain_summary = (
                f"Target repository's sandbox Dockerfile is missing required tooling"
                f"{f' ({items_label})' if items_label else ''} affecting {issue_refs}. "
                f"A human-gated fix PR ({pr_label}) is open and awaiting review."
            )
            suggested = (
                f"Review and merge {pr_label} ({gap_pr_url}) — waiting stories will rebuild "
                "the sandbox image and resume automatically."
            )
            action_kind: Literal["", "open_pr", "resolve_block"] = "open_pr"
        else:
            plain_summary = (
                f"Target repository's sandbox Dockerfile is missing required tooling"
                f"{f' ({items_label})' if items_label else ''} affecting {issue_refs}. "
                "This is a target-repo container configuration gap, not a VibeFab harness bug."
            )
            suggested = (
                "Run Frontier Block Resolver on an affected issue to propose a human-reviewable "
                "sandbox Dockerfile fix PR, or add the missing package/target manually."
            )
            action_kind = "resolve_block"
        alerts.append(
            FactoryHealthAlert(
                id="sandbox_tooling_gap",
                severity="warning",
                category="sandbox_tooling",
                title=title,
                plain_english_summary=plain_summary,
                suggested_fix=suggested,
                occurrences=len(sandbox_gap_hits),
                affected_issues=issues,
                run_ids=[r.run_id for r in sandbox_gap_hits[:5]],
                missing_items=missing_items[:8],
                pr_number=gap_pr_number,
                pr_url=gap_pr_url,
                action_kind=action_kind,
            )
        )

    # 2. Repeated Merge round cap exhaustion
    merge_cap_hits = _collect(
        "merge_round_exhaustion",
        lambda r: bool(_MERGE_CAP_RE.search(r.reason or "")),
    )
    if merge_cap_hits:
        issues = sorted({r.issue_number for r in merge_cap_hits})
        alerts.append(
            FactoryHealthAlert(
                id="merge_round_exhaustion",
                severity="warning" if len(merge_cap_hits) == 1 else "critical",
                category="efficiency",
                title=f"Merge gate round limit hit ({len(merge_cap_hits)}x)",
                plain_english_summary=(
                    f"Issue(s) {', '.join(f'#{n}' for n in issues)} ran out of Merge gate rework rounds "
                    "and stopped in Needs human."
                ),
                suggested_fix=(
                    "Check whether local builds are missing a compiler/platform check or enable "
                    "Frontier assist escalation after 2 Merge rejections."
                ),
                occurrences=len(merge_cap_hits),
                affected_issues=issues,
                run_ids=[r.run_id for r in merge_cap_hits[:5]],
            )
        )

    # 3. Zero-edit rework loops
    zero_edit_hits = _collect(
        "zero_edit_rework",
        lambda r: bool(_ZERO_EDIT_RE.search(r.reason or "")),
    )
    if zero_edit_hits:
        issues = sorted({r.issue_number for r in zero_edit_hits})
        alerts.append(
            FactoryHealthAlert(
                id="zero_edit_rework",
                severity="warning",
                category="factory_bug",
                title=f"Zero-edit build loop ({len(zero_edit_hits)}x)",
                plain_english_summary=(
                    f"{len(zero_edit_hits)} run(s) exited Build without changing any files — usually "
                    "caused by context compaction or an overly tight plan allowlist."
                ),
                suggested_fix=(
                    "Check the Build transcript for read-only looping or allowlist rejections."
                ),
                occurrences=len(zero_edit_hits),
                affected_issues=issues,
                run_ids=[r.run_id for r in zero_edit_hits[:5]],
            )
        )

    # 4. High Needs-Human streak (>= 2 of last 5 completed runs)
    recent_five = _filter_undismissed(completed[:5], "needs_human_streak", dismissed_before)
    needs_human_recent = [r for r in recent_five if r.final_status == StatusLabel.NEEDS_HUMAN]
    if len(needs_human_recent) >= 2:
        issues = sorted({r.issue_number for r in needs_human_recent})
        alerts.append(
            FactoryHealthAlert(
                id="needs_human_streak",
                severity="critical" if len(needs_human_recent) >= 3 else "warning",
                category="factory_bug",
                title=f"{len(needs_human_recent)} of last {len(recent_five)} runs hit Needs human",
                plain_english_summary=(
                    "Multiple recent runs are stalling instead of merging cleanly — this usually "
                    "points to a factory routing, prompt, or environment issue."
                ),
                suggested_fix=(
                    "Review the common failure pattern across these runs before letting the queue "
                    "burn more tokens."
                ),
                occurrences=len(needs_human_recent),
                affected_issues=issues,
                run_ids=[r.run_id for r in needs_human_recent],
            )
        )

    # 5. Heavy token burn without merging (> 1,000,000 uncached tokens on a non-merged run)
    heavy_waste = _collect(
        "high_token_burn_no_merge",
        lambda r: r.final_status != StatusLabel.DONE and _run_uncached_tokens(r) >= 1_000_000,
    )
    if heavy_waste:
        issues = sorted({r.issue_number for r in heavy_waste})
        max_tok = max(_run_uncached_tokens(r) for r in heavy_waste)
        alerts.append(
            FactoryHealthAlert(
                id="high_token_burn_no_merge",
                severity="warning",
                category="efficiency",
                title=f"High token burn without merge ({len(heavy_waste)} run{'s' if len(heavy_waste) != 1 else ''})",
                plain_english_summary=(
                    f"{len(heavy_waste)} run(s) spent up to {max_tok / 1_000_000:.2f}M uncached tokens "
                    "without merging."
                ),
                suggested_fix=(
                    "Check for redundant rework stages, oversized stories, or repeated local retries."
                ),
                occurrences=len(heavy_waste),
                affected_issues=issues,
                run_ids=[r.run_id for r in heavy_waste[:5]],
            )
        )

    # 6. Provider / API instability (>= 2 recent provider errors)
    provider_hits = _collect(
        "provider_instability",
        lambda r: bool(_PROVIDER_ERR_RE.search(r.reason or "")),
    )
    if len(provider_hits) >= 2:
        issues = sorted({r.issue_number for r in provider_hits})
        alerts.append(
            FactoryHealthAlert(
                id="provider_instability",
                severity="warning",
                category="infra",
                title=f"Repeated provider or API errors ({len(provider_hits)}x)",
                plain_english_summary=(
                    f"{len(provider_hits)} recent runs hit a Frontier CLI, local LLM, or rate-limit error."
                ),
                suggested_fix="Check local Ollama/vLLM health and Frontier CLI authentication/quota.",
                occurrences=len(provider_hits),
                affected_issues=issues,
                run_ids=[r.run_id for r in provider_hits[:5]],
            )
        )

    if any(a.severity == "critical" for a in alerts):
        status: Literal["healthy", "warning", "critical"] = "critical"
        summary = f"{len(alerts)} factory health issue(s) need attention."
    elif alerts:
        status = "warning"
        summary = f"{len(alerts)} factory health warning(s) detected across recent runs."
    else:
        status = "healthy"
        summary = f"Last {len(completed)} run(s) show no systemic factory bugs."

    return FactoryHealthReport(
        status=status,
        summary=summary,
        analyzed_runs=len(completed),
        alerts=alerts,
    )
