"""Effectiveness, User-Story effort, and Frontier cost-savings analytics for the VibeFab dashboard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any, Literal

from pydantic import BaseModel, Field

from vibefab.audit import (
    LOOPBACK_DECISIONS,
    AuditStore,
    classify_role_event,
    compute_run_provenance,
    event_uncached_tokens,
    normalize_lifecycle_stage,
)
from vibefab.models import RunSummary, StatusLabel


class FrontierBenchmark(BaseModel):
    """Published cloud API pricing benchmark (USD per 1M tokens) for counterfactual cost modeling."""

    id: str
    label: str
    provider: str
    input_per_1m_usd: float
    cached_input_per_1m_usd: float
    output_per_1m_usd: float


FRONTIER_BENCHMARKS: tuple[FrontierBenchmark, ...] = (
    FrontierBenchmark(
        id="claude-sonnet-4-6",
        label="Claude Sonnet 4.6",
        provider="Anthropic",
        input_per_1m_usd=3.00,
        cached_input_per_1m_usd=0.30,
        output_per_1m_usd=15.00,
    ),
    FrontierBenchmark(
        id="claude-opus-4-6",
        label="Claude Opus 4.6",
        provider="Anthropic",
        input_per_1m_usd=5.00,
        cached_input_per_1m_usd=0.50,
        output_per_1m_usd=25.00,
    ),
    FrontierBenchmark(
        id="gpt-5.2",
        label="GPT-5.2 / Codex",
        provider="OpenAI",
        input_per_1m_usd=1.75,
        cached_input_per_1m_usd=0.175,
        output_per_1m_usd=14.00,
    ),
    FrontierBenchmark(
        id="gemini-2.5-pro",
        label="Gemini 2.5 Pro",
        provider="Google",
        input_per_1m_usd=1.25,
        cached_input_per_1m_usd=0.3125,
        output_per_1m_usd=10.00,
    ),
)

DEFAULT_BENCHMARK_ID = "claude-sonnet-4-6"
DEFAULT_FRONTIER_EFFICIENCY = 0.65

_BENCHMARK_BY_ID: dict[str, FrontierBenchmark] = {b.id: b for b in FRONTIER_BENCHMARKS}

_STAGE_LABELS: dict[str, str] = {
    "spec": "Spec",
    "plan": "Plan",
    "build": "Build",
    "fallback_unblock": "Frontier Unblock",
    "test": "Test",
    "code_review": "Code Review",
    "security_review": "Security Review",
    "adversarial_security": "Adversarial Security",
    "ux_ui_review": "UX/UI Review",
    "accept": "Accept",
    "publish": "Publish",
    "merge": "Merge Gate",
    "rescoper": "Rescoper",
    "block_resolver": "Block Resolver",
}

_STAGE_ORDER: tuple[str, ...] = (
    "spec",
    "plan",
    "build",
    "fallback_unblock",
    "test",
    "code_review",
    "security_review",
    "adversarial_security",
    "ux_ui_review",
    "accept",
    "merge",
    "rescoper",
    "block_resolver",
)

_FAIL_DECISIONS: frozenset[str] = frozenset(
    set(LOOPBACK_DECISIONS)
    | {
        "blocked",
        "error",
        "timeout",
        "stalled",
        "approve_merge_failed",
        "parent_request_changes",
        "parent_reject",
        "parent_fail",
        "provider_error",
        "escalate_to_human",
        "escalate_missing_evidence",
    }
)

_NEUTRAL_MERGE_DECISIONS: frozenset[str] = frozenset({"pending_ci", "skipped"})

RunKind = Literal["pipeline", "merge", "rescope", "block_resolver"]


def _is_fail_decision(stage: str, decision: str) -> bool:
    """Return True if `decision` represents a stage failure, rejection, or loopback."""
    dec = (decision or "").strip().lower()
    if not dec:
        return False
    if dec in _FAIL_DECISIONS:
        return True
    if stage == "block_resolver":
        if dec.startswith("escalate"):
            return True
        if any(
            tok in dec
            for tok in ("failed", "error", "violation", "empty_diff", "disallowed")
        ):
            return True
    return False


def _classify_run_kind(run_id: str, event_stages: list[str]) -> RunKind:
    """Classify an audit run row as a full pipeline attempt vs. standalone merge/rescope/resolver."""
    rid = (run_id or "").strip().lower()
    if rid.startswith("uat-"):
        return "merge"
    if rid.startswith("rescope-"):
        return "rescope"
    if rid.startswith("resolve-"):
        return "block_resolver"
    non_pub = [s for s in event_stages if s and s != "publish"]
    if non_pub:
        if all(s == "merge" for s in non_pub):
            return "merge"
        if all(s == "rescoper" for s in non_pub):
            return "rescope"
        if all(s == "block_resolver" for s in non_pub):
            return "block_resolver"
    return "pipeline"


def _count_execution_attempts(
    bucket_runs: list[RunSummary],
    run_metrics: dict[str, dict[str, Any]],
) -> int:
    """Count execution attempts without double-counting standalone Merge or Rescope runs."""
    if not bucket_runs:
        return 0
    exec_runs = sum(
        1
        for r in bucket_runs
        if run_metrics[r.run_id]["run_kind"] in {"pipeline", "block_resolver"}
    )
    return exec_runs if exec_runs > 0 else 1


def resolve_benchmark(benchmark_id: str | None) -> FrontierBenchmark:
    """Resolve a Frontier cloud pricing benchmark by ID, falling back to the default."""
    cleaned = (benchmark_id or "").strip().lower()
    return _BENCHMARK_BY_ID.get(cleaned, _BENCHMARK_BY_ID[DEFAULT_BENCHMARK_ID])


def price_tokens_usd(
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    benchmark: FrontierBenchmark,
) -> float:
    """Compute cloud API cost (USD) for the given token counts under `benchmark`."""
    prompt = max(0, int(prompt_tokens))
    cached = max(0, min(int(cached_tokens), prompt))
    uncached_prompt = max(0, prompt - cached)
    completion = max(0, int(completion_tokens))
    return (
        (uncached_prompt / 1_000_000.0) * benchmark.input_per_1m_usd
        + (cached / 1_000_000.0) * benchmark.cached_input_per_1m_usd
        + (completion / 1_000_000.0) * benchmark.output_per_1m_usd
    )


def _parse_iso_dt(raw: str) -> datetime | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def _run_duration_seconds(run: RunSummary) -> float:
    start = _parse_iso_dt(run.started_at)
    end = _parse_iso_dt(run.finished_at)
    if start is not None and end is not None:
        delta = (end - start).total_seconds()
        if delta >= 0:
            return delta
    return max(0.0, float(run.throughput.generation_seconds or 0.0))


def _pct(num: float, denom: float) -> float:
    if denom <= 0:
        return 0.0
    return round((num / denom) * 100.0, 1)


def _safe_median(values: list[float]) -> float:
    if not values:
        return 0.0
    return round(float(median(values)), 2)


def _safe_avg(values: list[float]) -> float:
    if not values:
        return 0.0
    return round(sum(values) / len(values), 2)


class VerdictSignal(BaseModel):
    tone: Literal["emerald", "amber", "crimson", "slate"]
    label: str
    value: str


class EffectivenessVerdict(BaseModel):
    tone: Literal["emerald", "amber", "crimson", "slate"]
    label: str
    headline: str
    detail: str
    signals: list[VerdictSignal] = Field(default_factory=list)


class CostComparisonMetrics(BaseModel):
    billing_mode: Literal["cli_plan", "api", "hybrid"] = "cli_plan"
    actual_total_cost_usd: float = 0.0
    settled_actual_cost_usd: float = 0.0
    in_progress_frontier_equiv_cost_usd: float = 0.0
    actual_recorded_cost_usd: float = 0.0
    actual_local_cost_usd: float = 0.0
    actual_frontier_cost_usd: float = 0.0
    estimated_unpriced_frontier_cost_usd: float = 0.0
    unpriced_frontier_events: int = 0
    frontier_token_parity_cost_usd: float = 0.0
    frontier_adjusted_cost_usd: float = 0.0
    gross_savings_usd: float = 0.0
    gross_savings_pct: float = 0.0
    net_savings_usd: float = 0.0
    net_savings_pct: float = 0.0
    cost_per_delivered_story_usd: float | None = None
    frontier_cost_per_delivered_story_usd: float | None = None
    wasted_cost_usd: float = 0.0
    wasted_cost_pct: float = 0.0
    wasted_uncached_tokens: int = 0
    wasted_tokens_pct: float = 0.0
    stalled_cost_usd: float = 0.0
    stalled_cost_pct: float = 0.0
    stalled_uncached_tokens: int = 0
    stalled_tokens_pct: float = 0.0
    rework_cost_usd: float = 0.0
    rework_cost_pct: float = 0.0
    rework_uncached_tokens: int = 0
    rework_tokens_pct: float = 0.0


class TokenTierMetrics(BaseModel):
    local_prompt_tokens: int = 0
    local_cached_tokens: int = 0
    local_completion_tokens: int = 0
    local_uncached_tokens: int = 0
    frontier_prompt_tokens: int = 0
    frontier_cached_tokens: int = 0
    frontier_completion_tokens: int = 0
    frontier_uncached_tokens: int = 0
    local_share_pct: float = 0.0
    frontier_share_pct: float = 0.0
    local_cache_hit_pct: float = 0.0
    frontier_cache_hit_pct: float = 0.0
    local_calls: int = 0
    frontier_calls: int = 0
    deterministic_calls: int = 0


class AttemptBucket(BaseModel):
    bucket: str
    stories: int
    delivered: int
    stalled: int


class EffectivenessMetrics(BaseModel):
    total_stories: int = 0
    delivered_stories: int = 0
    awaiting_merge_stories: int = 0
    in_progress_stories: int = 0
    needs_human_stories: int = 0
    blocked_stories: int = 0
    total_runs: int = 0
    total_sub_tasks_rolled_up: int = 0
    stories_split_count: int = 0
    story_delivery_rate_pct: float = 0.0
    first_pass_story_rate_pct: float = 0.0
    autonomous_local_story_rate_pct: float = 0.0
    local_only_story_rate_pct: float = 0.0
    needs_human_rate_pct: float = 0.0
    fallback_unblock_story_rate_pct: float = 0.0
    rescope_story_rate_pct: float = 0.0
    merge_first_pass_rate_pct: float = 0.0
    effort_basis: Literal["delivered", "all"] = "delivered"
    avg_attempts_per_story: float = 0.0
    median_attempts_per_story: float = 0.0
    max_attempts_per_story: int = 0
    avg_turns_per_story: float = 0.0
    median_turns_per_story: float = 0.0
    max_turns_per_story: int = 0
    avg_local_turns_per_story: float = 0.0
    avg_frontier_turns_per_story: float = 0.0
    avg_rework_rounds_per_story: float = 0.0
    avg_merge_rounds_per_story: float = 0.0
    avg_sub_tasks_per_story: float = 0.0
    avg_duration_seconds_per_story: float = 0.0
    median_duration_seconds_per_story: float = 0.0
    avg_tokens_per_second: float = 0.0
    max_tokens_per_second: float = 0.0
    attempt_distribution: list[AttemptBucket] = Field(default_factory=list)


class StageFrictionEntry(BaseModel):
    stage: str
    label: str
    tier_primary: Literal["local", "frontier", "mixed", "deterministic"]
    total_calls: int
    pass_calls: int
    fail_calls: int
    fail_rate_pct: float
    uncached_tokens: int
    actual_cost_usd: float
    frontier_parity_cost_usd: float


class RoleBreakdownEntry(BaseModel):
    role: str
    label: str
    tier: Literal["local", "frontier", "deterministic"]
    calls: int
    fail_calls: int
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    uncached_tokens: int
    actual_cost_usd: float
    frontier_parity_cost_usd: float


class TimelinePoint(BaseModel):
    date: str
    runs: int
    merged_runs: int
    rework_runs: int
    failed_runs: int
    actual_cost_usd: float
    frontier_adjusted_cost_usd: float
    frontier_parity_cost_usd: float
    cumulative_actual_cost_usd: float
    cumulative_frontier_adjusted_cost_usd: float
    local_uncached_tokens: int
    frontier_uncached_tokens: int


class StorySubTaskRow(BaseModel):
    issue_number: int
    title: str
    latest_status: str
    run_attempts: int
    rework_rounds: int
    merge_rounds: int
    llm_turns: int
    local_turns: int
    frontier_turns: int
    duration_seconds: float
    actual_cost_usd: float
    latest_run_id: str


StoryOutcome = Literal["delivered", "awaiting_merge", "in_progress", "needs_human", "blocked"]


class UserStoryRow(BaseModel):
    story_number: int
    target_repo: str
    title: str
    outcome: StoryOutcome
    latest_status: str
    first_pass: bool
    sub_task_count: int
    sub_tasks: list[StorySubTaskRow] = Field(default_factory=list)
    run_attempts: int
    rework_rounds: int
    merge_rounds: int
    llm_turns: int
    local_turns: int
    frontier_turns: int
    fallback_unblocks: int
    block_resolutions: int = 0
    rescopes: int
    duration_seconds: float
    local_uncached_tokens: int
    frontier_uncached_tokens: int
    local_share_pct: float
    actual_cost_usd: float
    frontier_parity_cost_usd: float
    frontier_adjusted_cost_usd: float
    net_savings_usd: float
    provenance_badge: str
    latest_run_id: str
    last_activity_at: str
    pr_number: int | None = None
    pr_url: str = ""


class RepoSummaryRow(BaseModel):
    target_repo: str
    stories: int
    delivered_stories: int
    delivery_rate_pct: float
    avg_attempts_per_story: float
    avg_turns_per_story: float
    actual_cost_usd: float
    frontier_adjusted_cost_usd: float
    net_savings_usd: float
    local_share_pct: float


class DashboardPayload(BaseModel):
    generated_at: str
    scope: Literal["repo", "all"]
    target_repo: str
    days: int
    benchmark: FrontierBenchmark
    available_benchmarks: list[FrontierBenchmark]
    frontier_efficiency: float
    verdict: EffectivenessVerdict
    cost_comparison: CostComparisonMetrics
    tokens: TokenTierMetrics
    effectiveness: EffectivenessMetrics
    stage_friction: list[StageFrictionEntry] = Field(default_factory=list)
    role_breakdown: list[RoleBreakdownEntry] = Field(default_factory=list)
    timeline: list[TimelinePoint] = Field(default_factory=list)
    stories: list[UserStoryRow] = Field(default_factory=list)
    repos: list[RepoSummaryRow] = Field(default_factory=list)


def _resolve_root_story_number(
    issue_number: int,
    parent_map: dict[int, int],
) -> int:
    """Follow `split_from` links (with cycle protection) up to the root User Story number."""
    curr = issue_number
    seen: set[int] = {curr}
    while curr in parent_map:
        nxt = parent_map[curr]
        if nxt <= 0 or nxt in seen:
            break
        seen.add(nxt)
        curr = nxt
    return curr


def _outcome_from_board_bucket(bucket: str | None) -> StoryOutcome | None:
    if not bucket:
        return None
    mapping: dict[str, StoryOutcome] = {
        "done": "delivered",
        "ready_for_merge": "awaiting_merge",
        "in_progress": "in_progress",
        "changes_requested": "in_progress",
        "ready_eligible": "in_progress",
        "waiting_on_dependencies": "in_progress",
        "needs_human": "needs_human",
        "blocked": "blocked",
    }
    return mapping.get(bucket)


def _outcome_from_runs(
    story_runs: list[RunSummary],
    story_number: int,
    sub_task_numbers: set[int],
) -> tuple[StoryOutcome, str]:
    """Infer a User Story's outcome when live GitHub board state is not available."""
    # Group latest run per constituent issue (runs are ordered newest-first).
    latest_by_issue: dict[int, RunSummary] = {}
    for run in story_runs:
        if run.issue_number not in latest_by_issue:
            latest_by_issue[run.issue_number] = run

    parent_latest = latest_by_issue.get(story_number)
    if parent_latest is not None and parent_latest.final_status == StatusLabel.DONE:
        return "delivered", StatusLabel.DONE.value

    sub_latest = [latest_by_issue[n] for n in sub_task_numbers if n in latest_by_issue]
    if sub_latest:
        statuses = [r.final_status for r in sub_latest]
        if all(st == StatusLabel.DONE for st in statuses):
            return "delivered", StatusLabel.DONE.value
        if any(st == StatusLabel.NEEDS_HUMAN for st in statuses):
            return "needs_human", StatusLabel.NEEDS_HUMAN.value
        if any(st == StatusLabel.BLOCKED for st in statuses):
            return "blocked", StatusLabel.BLOCKED.value
        if all(st in {StatusLabel.DONE, StatusLabel.READY_FOR_MERGE} for st in statuses):
            return "awaiting_merge", StatusLabel.READY_FOR_MERGE.value
        return "in_progress", sub_latest[0].final_status.value

    latest = story_runs[0]
    st = latest.final_status
    if st == StatusLabel.DONE:
        return "delivered", st.value
    if st == StatusLabel.READY_FOR_MERGE:
        return "awaiting_merge", st.value
    if st == StatusLabel.NEEDS_HUMAN:
        return "needs_human", st.value
    if st == StatusLabel.BLOCKED:
        return "blocked", st.value
    return "in_progress", st.value


def _synthesize_verdict(
    eff: EffectivenessMetrics,
    cost: CostComparisonMetrics,
    tokens: TokenTierMetrics,
) -> EffectivenessVerdict:
    if eff.total_stories == 0 or eff.total_runs == 0:
        return EffectivenessVerdict(
            tone="slate",
            label="No Run Data Yet",
            headline="Run at least one User Story to measure effectiveness and cloud savings.",
            detail=(
                "VibeFab compares actual hybrid cloud spend against a Frontier cloud baseline "
                "and rolls up all sub-tasks, rework rounds, and LLM turns back to each User Story."
            ),
            signals=[],
        )

    signals: list[VerdictSignal] = []
    is_cli_plan = cost.billing_mode == "cli_plan"
    resolved = eff.delivered_stories + eff.needs_human_stories + eff.blocked_stories
    settled_or_awaiting = resolved + eff.awaiting_merge_stories

    def _fmt_tok_short(n: int) -> str:
        if n >= 1_000_000:
            return f"{n / 1_000_000:.1f}M"
        if n >= 1_000:
            return f"{n / 1_000:.0f}k"
        return str(n)

    # All stories are actively in progress (none delivered, awaiting merge, or stalled yet):
    # never grade in-flight work as negative ROI / ineffective.
    if settled_or_awaiting == 0 and eff.in_progress_stories > 0:
        if tokens.local_uncached_tokens + tokens.frontier_uncached_tokens > 0:
            signals.append(
                VerdictSignal(
                    tone=(
                        "emerald"
                        if tokens.local_share_pct >= 70
                        else "amber"
                        if tokens.local_share_pct >= 45
                        else "crimson"
                    ),
                    label="Local GPU offload",
                    value=f"{tokens.local_share_pct:.0f}% local ({tokens.local_calls}L / {tokens.frontier_calls}F calls)",
                )
            )
        if is_cli_plan:
            signals.append(
                VerdictSignal(
                    tone="slate",
                    label="Frontier CLI usage",
                    value=f"{tokens.frontier_calls} calls ({_fmt_tok_short(tokens.frontier_uncached_tokens)} tok · $0 billed)",
                )
            )
        elif cost.actual_total_cost_usd > 0:
            signals.append(
                VerdictSignal(
                    tone="slate",
                    label="In-progress spend",
                    value=f"${cost.actual_total_cost_usd:.2f} across {eff.total_runs} runs",
                )
            )
        signals.append(
            VerdictSignal(
                tone="slate",
                label="Active User Stories",
                value=f"{eff.in_progress_stories} in progress",
            )
        )
        story_phrase = "User Story is" if eff.in_progress_stories == 1 else "User Stories are"
        detail = (
            f"Personal CLI plan ($0.00 API billed): local GPU is handling {tokens.local_share_pct:.0f}% "
            f"of uncached tokens ({tokens.local_calls} local vs. {tokens.frontier_calls} Frontier calls; "
            f"est. ${cost.frontier_token_parity_cost_usd:.2f} API-equivalent work so far). "
            "Effectiveness and net ROI settle once stories finish or stall."
            if is_cli_plan
            else (
                f"Local models are handling {tokens.local_share_pct:.0f}% of uncached tokens across "
                f"{eff.total_runs} run(s). Effectiveness and net savings settle once stories finish or stall."
            )
        )
        return EffectivenessVerdict(
            tone="slate",
            label="In Progress — Pending Delivery",
            headline=f"{eff.in_progress_stories} {story_phrase} actively running across {eff.total_runs} run(s).",
            detail=detail,
            signals=signals,
        )

    # Signal 1: Quota / Net savings vs Frontier (settled stories only)
    if cost.frontier_adjusted_cost_usd > 0:
        if cost.net_savings_usd >= 0:
            signals.append(
                VerdictSignal(
                    tone="emerald" if cost.net_savings_pct >= 35 else "amber",
                    label="Est. API value saved" if is_cli_plan else "Net cloud savings",
                    value=f"+${cost.net_savings_usd:.2f} ({cost.net_savings_pct:.0f}%)",
                )
            )
        else:
            signals.append(
                VerdictSignal(
                    tone="crimson",
                    label="Est. Frontier overhead" if is_cli_plan else "Net cloud savings",
                    value=(
                        f"+${abs(cost.net_savings_usd):.2f} API-equiv over direct Frontier"
                        if is_cli_plan
                        else f"-${abs(cost.net_savings_usd):.2f} (costing more than Frontier)"
                    ),
                )
            )
    elif cost.settled_actual_cost_usd > 0:
        signals.append(
            VerdictSignal(
                tone="crimson",
                label="Unrecovered Frontier quota" if is_cli_plan else "Unrecovered spend",
                value=(
                    f"{tokens.frontier_calls} CLI calls (~${cost.settled_actual_cost_usd:.2f} API-equiv) with 0 delivered"
                    if is_cli_plan
                    else f"${cost.settled_actual_cost_usd:.2f} with 0 stories delivered"
                ),
            )
        )

    # Signal 2: Story delivery vs escalation
    if resolved > 0:
        signals.append(
            VerdictSignal(
                tone=(
                    "emerald"
                    if eff.story_delivery_rate_pct >= 75
                    else "amber"
                    if eff.story_delivery_rate_pct >= 50
                    else "crimson"
                ),
                label="Story delivery rate",
                value=f"{eff.story_delivery_rate_pct:.0f}% ({eff.delivered_stories}/{resolved})",
            )
        )

    # Signal 3: Story effort (attempts & turns)
    if eff.avg_attempts_per_story > 0:
        signals.append(
            VerdictSignal(
                tone=(
                    "emerald"
                    if eff.avg_attempts_per_story <= 1.5
                    else "amber"
                    if eff.avg_attempts_per_story <= 2.5
                    else "crimson"
                ),
                label="Effort per User Story",
                value=f"{eff.avg_attempts_per_story:.1f} attempts · {eff.avg_turns_per_story:.1f} turns",
            )
        )

    # Signal 4: Local offload
    if tokens.local_uncached_tokens + tokens.frontier_uncached_tokens > 0:
        signals.append(
            VerdictSignal(
                tone=(
                    "emerald"
                    if tokens.local_share_pct >= 70
                    else "amber"
                    if tokens.local_share_pct >= 45
                    else "crimson"
                ),
                label="Local token offload",
                value=f"{tokens.local_share_pct:.0f}% local",
            )
        )

    # Verdict classification — explicitly highlights BOTH effectiveness and the inverse.
    negative_roi = cost.net_savings_usd < 0
    low_delivery = resolved >= 2 and eff.story_delivery_rate_pct < 50.0
    high_stalls = resolved >= 2 and eff.needs_human_rate_pct >= 40.0
    high_drag = (
        eff.avg_attempts_per_story > 2.5
        or eff.fallback_unblock_story_rate_pct >= 40.0
        or cost.stalled_cost_pct >= 35.0
    )

    if eff.delivered_stories == 0 and (eff.needs_human_stories > 0 or eff.blocked_stories > 0):
        usage_note = (
            f"Used {tokens.frontier_calls} Frontier CLI calls (~${cost.settled_actual_cost_usd:.2f} API-equiv, $0 billed)"
            if is_cli_plan
            else f"Spent ${cost.settled_actual_cost_usd:.2f}"
        )
        return EffectivenessVerdict(
            tone="crimson",
            label="Ineffective — No Stories Delivered",
            headline=(
                f"0 of {resolved} settled User Stories delivered "
                f"({eff.needs_human_stories} stalled in Needs Human, {eff.blocked_stories} blocked)."
            ),
            detail=(
                f"{usage_note} across {eff.total_runs} run(s) "
                "without shipping a merged User Story. Check stage friction and Factory Health alerts "
                "before running more backlog items."
            ),
            signals=signals,
        )

    if negative_roi or low_delivery or high_stalls:
        reasons: list[str] = []
        if negative_roi:
            if is_cli_plan:
                reasons.append(
                    f"Frontier CLI usage (~${cost.settled_actual_cost_usd:.2f} API-equiv) exceeded "
                    f"direct Frontier baseline (${cost.frontier_adjusted_cost_usd:.2f})"
                )
            else:
                reasons.append(
                    f"actual spend (${cost.settled_actual_cost_usd:.2f}) exceeded efficiency-adjusted "
                    f"Frontier baseline (${cost.frontier_adjusted_cost_usd:.2f})"
                )
        if low_delivery or high_stalls:
            reasons.append(
                f"only {eff.story_delivery_rate_pct:.0f}% of resolved User Stories merged "
                f"({eff.needs_human_rate_pct:.0f}% stalled/blocked)"
            )
        return EffectivenessVerdict(
            tone="crimson",
            label="Ineffective — High Drag or Negative ROI",
            headline="VibeFab is currently underperforming a direct Frontier workflow.",
            detail="Primary drag: " + "; ".join(reasons) + ".",
            signals=signals,
        )

    if (
        high_drag
        or (cost.frontier_adjusted_cost_usd > 0 and cost.net_savings_pct < 25.0)
        or (resolved > 0 and eff.story_delivery_rate_pct < 75.0)
    ):
        savings_phrase = (
            f"Offloading {tokens.local_share_pct:.0f}% locally (~${cost.net_savings_usd:.2f} API-equiv saved)"
            if is_cli_plan
            else f"Saving ${cost.net_savings_usd:.2f} ({cost.net_savings_pct:.0f}%)"
        )
        drag_parts: list[str] = []
        if eff.fallback_unblock_story_rate_pct > 0:
            drag_parts.append(f"{eff.fallback_unblock_story_rate_pct:.0f}% of stories needed Frontier assist")
        if cost.stalled_tokens_pct > 0:
            drag_parts.append(f"{cost.stalled_tokens_pct:.0f}% of tokens are in stalled stories")
        if cost.rework_tokens_pct > 0:
            drag_parts.append(
                f"{cost.rework_tokens_pct:.0f}% went to incremental rework/retries (prior branch work preserved)"
            )
        drag_clause = (
            ", while " + " and ".join(drag_parts) + "."
            if drag_parts
            else "."
        )
        return EffectivenessVerdict(
            tone="amber",
            label="Mixed — Rework or Escalation Drag",
            headline=(
                f"{savings_phrase}, but User Stories "
                f"average {eff.avg_attempts_per_story:.1f} attempts and {eff.avg_turns_per_story:.1f} LLM turns."
            ),
            detail=(
                f"Local models handled {tokens.local_share_pct:.0f}% of uncached tokens{drag_clause}"
            ),
            signals=signals,
        )

    effective_headline = (
        f"Personal CLI plan: offloading {tokens.local_share_pct:.0f}% locally (~${cost.net_savings_usd:.2f} "
        f"API-equiv saved) across {eff.delivered_stories} delivered User "
        f"{'Story' if eff.delivered_stories == 1 else 'Stories'}."
        if is_cli_plan
        else (
            f"Saving ${cost.net_savings_usd:.2f} ({cost.net_savings_pct:.0f}%) vs. "
            f"direct Frontier while delivering {eff.delivered_stories} User "
            f"{'Story' if eff.delivered_stories == 1 else 'Stories'}."
        )
    )
    return EffectivenessVerdict(
        tone="emerald",
        label="Effective & Quota-Saving" if is_cli_plan else "Effective & Cost-Saving",
        headline=effective_headline,
        detail=(
            f"Local models absorbed {tokens.local_share_pct:.0f}% of uncached tokens with "
            f"{eff.avg_attempts_per_story:.1f} avg attempts ({eff.avg_turns_per_story:.1f} LLM turns) "
            f"per User Story and {eff.first_pass_story_rate_pct:.0f}% first-pass delivery."
        ),
        signals=signals,
    )


def compute_dashboard(
    audit: AuditStore,
    *,
    scope: Literal["repo", "all"] = "repo",
    target_repo: str = "",
    days: int = 30,
    benchmark_id: str | None = None,
    frontier_efficiency: float = DEFAULT_FRONTIER_EFFICIENCY,
    board_issues: list[dict[str, Any]] | None = None,
) -> DashboardPayload:
    """Compute effectiveness, User-Story effort, and Frontier cost-savings analytics."""
    benchmark = resolve_benchmark(benchmark_id)
    clamped_efficiency = round(max(0.1, min(1.0, float(frontier_efficiency))), 2)
    clamped_days = max(0, min(int(days), 3650))
    now = datetime.now(UTC)
    since_iso = (
        (now - timedelta(days=clamped_days)).isoformat() if clamped_days > 0 else None
    )
    query_repo = target_repo if scope == "repo" and target_repo else None
    runs = audit.list_runs_since(
        since_iso=since_iso,
        limit=2000,
        target_repo=query_repo,
    )
    run_ids = [r.run_id for r in runs]
    events_by_run = audit.get_role_events_for_runs(run_ids)

    # Build parent-story hierarchy map from live board issues for the active target_repo.
    active_repo_lower = (target_repo or "").strip().lower()
    parent_map_active: dict[int, int] = {}
    board_issue_by_num: dict[int, dict[str, Any]] = {}
    for b_issue in board_issues or []:
        if not isinstance(b_issue, dict):
            continue
        num = b_issue.get("number")
        if not isinstance(num, int) or num <= 0:
            continue
        board_issue_by_num[num] = b_issue
        split_from = b_issue.get("split_from")
        if isinstance(split_from, int) and split_from > 0 and split_from != num:
            parent_map_active[num] = split_from
    # Second pass: honor flattened `sub_issues` on root parent stories — including when an
    # intermediate rescoped parent was closed/superseded and omitted from `board_issues`.
    for b_issue in board_issues or []:
        if not isinstance(b_issue, dict):
            continue
        num = b_issue.get("number")
        if not isinstance(num, int) or num <= 0:
            continue
        for sub in b_issue.get("sub_issues") or []:
            if isinstance(sub, dict):
                s_num = sub.get("number")
                if isinstance(s_num, int) and s_num > 0 and s_num != num:
                    existing_parent = parent_map_active.get(s_num)
                    if existing_parent is None or existing_parent not in board_issue_by_num:
                        parent_map_active[s_num] = num

    # Global accumulators
    local_prompt = 0
    local_cached = 0
    local_completion = 0
    local_uncached = 0
    frontier_prompt = 0
    frontier_cached = 0
    frontier_completion = 0
    frontier_uncached = 0
    local_calls_total = 0
    frontier_calls_total = 0
    deterministic_calls_total = 0

    recorded_local_cost = 0.0
    recorded_frontier_cost = 0.0
    estimated_unpriced_frontier_cost = 0.0
    unpriced_frontier_events = 0
    total_parity_cost = 0.0

    # Stage friction & role breakdown accumulators
    stage_stats: dict[str, dict[str, Any]] = {}
    role_stats: dict[tuple[str, str], dict[str, Any]] = {}
    merge_approvals = 0
    merge_total_verdicts = 0

    # Per-run computed economics (also feeds timeline & story rollups)
    run_metrics: dict[str, dict[str, Any]] = {}

    for run in runs:
        raw_events = events_by_run.get(run.run_id, [])
        prov = compute_run_provenance(raw_events)

        r_local_prompt = 0
        r_local_cached = 0
        r_local_completion = 0
        r_local_uncached = 0
        r_frontier_prompt = 0
        r_frontier_cached = 0
        r_frontier_completion = 0
        r_frontier_uncached = 0
        r_local_calls = 0
        r_frontier_calls = 0
        r_det_calls = 0
        r_actual_cost = 0.0
        r_parity_cost = 0.0
        r_merge_rounds = 0
        r_merge_fail_verdicts = 0
        r_fallback_unblocks = 0
        r_block_resolutions = 0
        r_rescopes = 0
        r_retry_cost = 0.0
        r_retry_uncached = 0
        r_event_stages: list[str] = []

        if raw_events:
            for ev in raw_events:
                role_raw = str(ev.get("role") or "").strip()
                model_raw = str(ev.get("model") or "").strip()
                decision_raw = str(ev.get("decision") or "").strip().lower()
                tier, eff_role = classify_role_event(
                    role_raw,
                    model_raw,
                    transcript_path=str(ev.get("transcript_path") or ""),
                )
                stage = normalize_lifecycle_stage(eff_role or role_raw)
                r_event_stages.append(stage)
                pt = max(0, int(ev.get("prompt_tokens") or 0))
                ct = max(0, min(int(ev.get("cached_tokens") or 0), pt))
                comp = max(0, int(ev.get("completion_tokens") or 0))
                uncached = event_uncached_tokens(ev)
                rec_cost = max(0.0, float(ev.get("estimated_cost_usd") or 0.0))
                parity_cost = price_tokens_usd(pt, ct, comp, benchmark)

                ev_actual_cost = rec_cost
                if tier == "frontier":
                    r_frontier_calls += 1
                    r_frontier_prompt += pt
                    r_frontier_cached += ct
                    r_frontier_completion += comp
                    r_frontier_uncached += uncached
                    recorded_frontier_cost += rec_cost
                    if rec_cost <= 0.0 and (pt + comp) > 0:
                        ev_actual_cost = parity_cost
                        estimated_unpriced_frontier_cost += parity_cost
                        unpriced_frontier_events += 1
                elif tier == "deterministic":
                    r_det_calls += 1
                    ev_actual_cost = 0.0
                    parity_cost = 0.0
                else:
                    r_local_calls += 1
                    r_local_prompt += pt
                    r_local_cached += ct
                    r_local_completion += comp
                    r_local_uncached += uncached
                    recorded_local_cost += rec_cost

                r_actual_cost += ev_actual_cost
                r_parity_cost += parity_cost

                is_fail = _is_fail_decision(stage, decision_raw)
                is_neutral_merge = stage == "merge" and decision_raw in _NEUTRAL_MERGE_DECISIONS

                if stage == "merge":
                    if not is_neutral_merge:
                        r_merge_rounds += 1
                    if decision_raw in {"approve", "approved", "pass", "merged"}:
                        merge_approvals += 1
                        merge_total_verdicts += 1
                    elif is_fail:
                        merge_total_verdicts += 1
                        r_merge_fail_verdicts += 1
                elif stage == "fallback_unblock":
                    r_fallback_unblocks += 1
                elif stage == "block_resolver":
                    r_block_resolutions += 1
                elif stage == "rescoper":
                    r_rescopes += 1

                # Track incremental in-run retry overhead (failed build retries & Frontier unblocks).
                if (stage == "build" and is_fail) or stage == "fallback_unblock":
                    r_retry_cost += ev_actual_cost
                    r_retry_uncached += uncached

                if stage != "publish" and not is_neutral_merge:
                    st_entry = stage_stats.setdefault(
                        stage,
                        {
                            "local_calls": 0,
                            "frontier_calls": 0,
                            "det_calls": 0,
                            "total_calls": 0,
                            "pass_calls": 0,
                            "fail_calls": 0,
                            "uncached_tokens": 0,
                            "actual_cost_usd": 0.0,
                            "frontier_parity_cost_usd": 0.0,
                        },
                    )
                    st_entry["total_calls"] += 1
                    if tier == "frontier":
                        st_entry["frontier_calls"] += 1
                    elif tier == "local":
                        st_entry["local_calls"] += 1
                    else:
                        st_entry["det_calls"] += 1
                    if is_fail:
                        st_entry["fail_calls"] += 1
                    else:
                        st_entry["pass_calls"] += 1
                    st_entry["uncached_tokens"] += uncached
                    st_entry["actual_cost_usd"] += ev_actual_cost
                    st_entry["frontier_parity_cost_usd"] += parity_cost

                rk = (eff_role or stage, tier)
                r_entry = role_stats.setdefault(
                    rk,
                    {
                        "calls": 0,
                        "fail_calls": 0,
                        "prompt_tokens": 0,
                        "cached_tokens": 0,
                        "completion_tokens": 0,
                        "uncached_tokens": 0,
                        "actual_cost_usd": 0.0,
                        "frontier_parity_cost_usd": 0.0,
                    },
                )
                r_entry["calls"] += 1
                if is_fail:
                    r_entry["fail_calls"] += 1
                r_entry["prompt_tokens"] += pt
                r_entry["cached_tokens"] += ct
                r_entry["completion_tokens"] += comp
                r_entry["uncached_tokens"] += uncached
                r_entry["actual_cost_usd"] += ev_actual_cost
                r_entry["frontier_parity_cost_usd"] += parity_cost
        else:
            # Fallback for runs without role_events rows (legacy or immediate failure).
            pt = max(0, int(run.usage.prompt_tokens))
            ct = max(0, min(int(run.usage.cached_tokens), pt))
            comp = max(0, int(run.usage.completion_tokens))
            uncached = max(0, pt - ct) + comp
            rec_cost = max(0.0, float(run.usage.estimated_cost_usd))
            r_local_prompt = pt
            r_local_cached = ct
            r_local_completion = comp
            r_local_uncached = uncached
            r_actual_cost = rec_cost
            r_parity_cost = price_tokens_usd(pt, ct, comp, benchmark)
            recorded_local_cost += rec_cost

        run_kind = _classify_run_kind(run.run_id, r_event_stages)
        if run_kind == "block_resolver" and r_block_resolutions == 0:
            r_block_resolutions = 1

        local_prompt += r_local_prompt
        local_cached += r_local_cached
        local_completion += r_local_completion
        local_uncached += r_local_uncached
        frontier_prompt += r_frontier_prompt
        frontier_cached += r_frontier_cached
        frontier_completion += r_frontier_completion
        frontier_uncached += r_frontier_uncached
        local_calls_total += r_local_calls
        frontier_calls_total += r_frontier_calls
        deterministic_calls_total += r_det_calls
        total_parity_cost += r_parity_cost

        run_metrics[run.run_id] = {
            "run": run,
            "run_kind": run_kind,
            "provenance": prov,
            "local_uncached": r_local_uncached,
            "frontier_uncached": r_frontier_uncached,
            "local_calls": r_local_calls,
            "frontier_calls": r_frontier_calls,
            "det_calls": r_det_calls,
            "actual_cost": r_actual_cost,
            "parity_cost": r_parity_cost,
            "merge_rounds": r_merge_rounds,
            "merge_fail_verdicts": r_merge_fail_verdicts,
            "fallback_unblocks": r_fallback_unblocks,
            "block_resolutions": r_block_resolutions,
            "rescopes": r_rescopes,
            "retry_cost": r_retry_cost,
            "retry_uncached": r_retry_uncached,
            "duration_seconds": _run_duration_seconds(run),
        }

    # Group runs into User Stories (rolling up sub-tasks via `split_from`).
    story_buckets: dict[tuple[str, int], list[RunSummary]] = {}
    for run in runs:
        repo_key = (run.target_repo or target_repo or "").strip()
        repo_lower = repo_key.lower()
        if repo_lower == active_repo_lower and parent_map_active:
            root_story_num = _resolve_root_story_number(run.issue_number, parent_map_active)
        else:
            root_story_num = run.issue_number
        story_buckets.setdefault((repo_key, root_story_num), []).append(run)

    story_rows: list[UserStoryRow] = []
    total_adjusted_frontier_cost = 0.0
    settled_actual_cost = 0.0
    in_progress_actual_cost = 0.0
    stalled_cost_usd = 0.0
    stalled_uncached_tokens = 0
    rework_cost_usd = 0.0
    rework_uncached_tokens = 0
    total_sub_tasks_rolled_up = 0
    settled_run_ids: set[str] = set()

    for (repo_key, story_num), s_runs in story_buckets.items():
        # s_runs are already ordered newest-first from list_runs_since.
        is_active_repo = repo_key.lower() == active_repo_lower
        board_story = board_issue_by_num.get(story_num) if is_active_repo else None

        # Partition constituent sub-tasks vs parent direct runs.
        sub_runs_by_issue: dict[int, list[RunSummary]] = {}
        for r in s_runs:
            if r.issue_number != story_num:
                sub_runs_by_issue.setdefault(r.issue_number, []).append(r)

        # Also include tracked sub-issues from board if known.
        sub_task_rows: list[StorySubTaskRow] = []
        for sub_num, sub_runs in sorted(sub_runs_by_issue.items()):
            sub_latest = sub_runs[0]
            sub_board = board_issue_by_num.get(sub_num) if is_active_repo else None
            sub_title = (
                str(sub_board.get("title") or "").strip()
                if isinstance(sub_board, dict)
                else ""
            ) or sub_latest.issue_title
            sub_attempts = _count_execution_attempts(sub_runs, run_metrics)
            sub_reworks = sum(
                int(r.rework_cycles)
                + (1 if r.is_rework and run_metrics[r.run_id]["run_kind"] == "pipeline" else 0)
                for r in sub_runs
            )
            sub_merges = sum(int(run_metrics[r.run_id]["merge_rounds"]) for r in sub_runs)
            sub_local_turns = sum(int(run_metrics[r.run_id]["local_calls"]) for r in sub_runs)
            sub_frontier_turns = sum(int(run_metrics[r.run_id]["frontier_calls"]) for r in sub_runs)
            sub_dur = sum(float(run_metrics[r.run_id]["duration_seconds"]) for r in sub_runs)
            sub_cost = sum(float(run_metrics[r.run_id]["actual_cost"]) for r in sub_runs)
            sub_task_rows.append(
                StorySubTaskRow(
                    issue_number=sub_num,
                    title=sub_title,
                    latest_status=sub_latest.final_status.value,
                    run_attempts=sub_attempts,
                    rework_rounds=sub_reworks,
                    merge_rounds=sub_merges,
                    llm_turns=sub_local_turns + sub_frontier_turns,
                    local_turns=sub_local_turns,
                    frontier_turns=sub_frontier_turns,
                    duration_seconds=round(sub_dur, 1),
                    actual_cost_usd=round(sub_cost, 6),
                    latest_run_id=sub_latest.run_id,
                )
            )

        total_sub_tasks_rolled_up += len(sub_task_rows)

        # Determine story title & outcome.
        parent_direct_runs = [r for r in s_runs if r.issue_number == story_num]
        story_title = (
            str(board_story.get("title") or "").strip()
            if isinstance(board_story, dict)
            else ""
        )
        if not story_title:
            if parent_direct_runs:
                story_title = parent_direct_runs[0].issue_title
            else:
                story_title = s_runs[0].issue_title

        board_outcome = (
            _outcome_from_board_bucket(str(board_story.get("bucket") or ""))
            if isinstance(board_story, dict)
            else None
        )
        inferred_outcome, inferred_status = _outcome_from_runs(
            s_runs, story_num, set(sub_runs_by_issue.keys())
        )
        outcome: StoryOutcome = board_outcome or inferred_outcome
        latest_status = (
            str(board_story.get("status_label") or "")
            if isinstance(board_story, dict) and board_story.get("status_label")
            else inferred_status
        )
        if outcome == "delivered":
            latest_status = StatusLabel.DONE.value

        # Roll up story-level metrics across parent + all sub-tasks.
        run_attempts = _count_execution_attempts(s_runs, run_metrics)
        rework_rounds = sum(
            int(r.rework_cycles)
            + (1 if r.is_rework and run_metrics[r.run_id]["run_kind"] == "pipeline" else 0)
            for r in s_runs
        )
        merge_rounds = sum(int(run_metrics[r.run_id]["merge_rounds"]) for r in s_runs)
        merge_fail_verdicts = sum(
            int(run_metrics[r.run_id]["merge_fail_verdicts"]) for r in s_runs
        )
        local_turns = sum(int(run_metrics[r.run_id]["local_calls"]) for r in s_runs)
        frontier_turns = sum(int(run_metrics[r.run_id]["frontier_calls"]) for r in s_runs)
        llm_turns = local_turns + frontier_turns
        fallback_unblocks = sum(int(run_metrics[r.run_id]["fallback_unblocks"]) for r in s_runs)
        block_resolutions = sum(int(run_metrics[r.run_id]["block_resolutions"]) for r in s_runs)
        rescopes = sum(int(run_metrics[r.run_id]["rescopes"]) for r in s_runs)
        duration_seconds = sum(float(run_metrics[r.run_id]["duration_seconds"]) for r in s_runs)
        s_local_uncached = sum(int(run_metrics[r.run_id]["local_uncached"]) for r in s_runs)
        s_frontier_uncached = sum(int(run_metrics[r.run_id]["frontier_uncached"]) for r in s_runs)
        s_actual_cost = sum(float(run_metrics[r.run_id]["actual_cost"]) for r in s_runs)
        s_parity_cost = sum(float(run_metrics[r.run_id]["parity_cost"]) for r in s_runs)

        # Honest counterfactual: only delivered or awaiting-merge stories earn Frontier value credit.
        # Stalled (needs_human/blocked) stories deliver $0 credit so their spend hurts Net Savings.
        # Actively in-progress stories are kept out of settled Net Savings so in-flight work never
        # looks like negative ROI before it finishes.
        if outcome in {"delivered", "awaiting_merge"}:
            s_adjusted_frontier = s_parity_cost * clamped_efficiency
            settled_actual_cost += s_actual_cost
            s_net_savings = s_adjusted_frontier - s_actual_cost
            settled_run_ids.update(r.run_id for r in s_runs)
        elif outcome == "in_progress":
            s_adjusted_frontier = 0.0
            in_progress_actual_cost += s_actual_cost
            s_net_savings = 0.0
        else:
            s_adjusted_frontier = 0.0
            settled_actual_cost += s_actual_cost
            s_net_savings = s_adjusted_frontier - s_actual_cost
            settled_run_ids.update(r.run_id for r in s_runs)

        total_adjusted_frontier_cost += s_adjusted_frontier

        # Track unrecovered (stalled) spend vs. incremental rework/retry overhead.
        # VibeFab preserves committed checkpoints and PR branches across runs, so prior runs
        # on delivered or active stories are preserved productive work — NOT waste.
        if outcome in {"needs_human", "blocked"}:
            stalled_cost_usd += s_actual_cost
            stalled_uncached_tokens += s_local_uncached + s_frontier_uncached
        else:
            for r in s_runs:
                rm = run_metrics[r.run_id]
                r_kind = rm["run_kind"]
                if r_kind == "block_resolver" or (r_kind == "pipeline" and r.is_rework):
                    rework_cost_usd += float(rm["actual_cost"])
                    rework_uncached_tokens += int(rm["local_uncached"]) + int(
                        rm["frontier_uncached"]
                    )
                else:
                    rework_cost_usd += float(rm["retry_cost"])
                    rework_uncached_tokens += int(rm["retry_uncached"])

        # Provenance badge rolled up across all runs of the story.
        all_story_events: list[dict[str, Any]] = []
        for r in reversed(s_runs):
            all_story_events.extend(events_by_run.get(r.run_id, []))
        story_prov = compute_run_provenance(all_story_events)

        s_total_uncached = s_local_uncached + s_frontier_uncached
        if s_total_uncached > 0:
            s_local_share = _pct(s_local_uncached, s_total_uncached)
        elif llm_turns > 0:
            s_local_share = _pct(local_turns, llm_turns)
        else:
            s_local_share = 0.0

        first_pass = (
            outcome == "delivered"
            and run_attempts == 1
            and len(sub_task_rows) == 0
            and rework_rounds == 0
            and fallback_unblocks == 0
            and block_resolutions == 0
            and rescopes == 0
            and merge_fail_verdicts == 0
        )

        newest_run = s_runs[0]
        pr_number = newest_run.pr_number
        pr_url = newest_run.pr_url
        if pr_number is None:
            for r in s_runs:
                if r.pr_number is not None:
                    pr_number = r.pr_number
                    pr_url = r.pr_url
                    break

        story_rows.append(
            UserStoryRow(
                story_number=story_num,
                target_repo=repo_key,
                title=story_title,
                outcome=outcome,
                latest_status=latest_status,
                first_pass=first_pass,
                sub_task_count=len(sub_task_rows),
                sub_tasks=sub_task_rows,
                run_attempts=run_attempts,
                rework_rounds=rework_rounds,
                merge_rounds=merge_rounds,
                llm_turns=llm_turns,
                local_turns=local_turns,
                frontier_turns=frontier_turns,
                fallback_unblocks=fallback_unblocks,
                block_resolutions=block_resolutions,
                rescopes=rescopes,
                duration_seconds=round(duration_seconds, 1),
                local_uncached_tokens=s_local_uncached,
                frontier_uncached_tokens=s_frontier_uncached,
                local_share_pct=s_local_share,
                actual_cost_usd=round(s_actual_cost, 6),
                frontier_parity_cost_usd=round(s_parity_cost, 6),
                frontier_adjusted_cost_usd=round(s_adjusted_frontier, 6),
                net_savings_usd=round(s_net_savings, 6),
                provenance_badge=str(story_prov["badge"]),
                latest_run_id=newest_run.run_id,
                last_activity_at=newest_run.finished_at or newest_run.started_at,
                pr_number=pr_number,
                pr_url=pr_url,
            )
        )

    # Sort stories by most recent activity descending.
    story_rows.sort(key=lambda s: s.last_activity_at, reverse=True)

    # Compute effectiveness metrics across User Stories.
    total_stories = len(story_rows)
    delivered_list = [s for s in story_rows if s.outcome == "delivered"]
    awaiting_list = [s for s in story_rows if s.outcome == "awaiting_merge"]
    in_progress_list = [s for s in story_rows if s.outcome == "in_progress"]
    needs_human_list = [s for s in story_rows if s.outcome == "needs_human"]
    blocked_list = [s for s in story_rows if s.outcome == "blocked"]

    delivered_count = len(delivered_list)
    resolved_count = delivered_count + len(needs_human_list) + len(blocked_list)

    effort_pool = delivered_list if delivered_list else story_rows
    effort_basis: Literal["delivered", "all"] = "delivered" if delivered_list else "all"

    attempts_vals = [float(s.run_attempts) for s in effort_pool]
    turns_vals = [float(s.llm_turns) for s in effort_pool]
    local_turns_vals = [float(s.local_turns) for s in effort_pool]
    frontier_turns_vals = [float(s.frontier_turns) for s in effort_pool]
    rework_vals = [float(s.rework_rounds) for s in effort_pool]
    merge_vals = [float(s.merge_rounds) for s in effort_pool]
    sub_task_vals = [float(s.sub_task_count) for s in effort_pool]
    duration_vals = [float(s.duration_seconds) for s in effort_pool]

    # Attempt distribution across all User Stories (1, 2, 3, 4+).
    dist_buckets: list[tuple[str, int, int | None]] = [
        ("1 attempt", 1, 1),
        ("2 attempts", 2, 2),
        ("3 attempts", 3, 3),
        ("4+ attempts", 4, None),
    ]
    attempt_distribution: list[AttemptBucket] = []
    for label, lo, hi in dist_buckets:
        matching = [
            s
            for s in story_rows
            if s.run_attempts >= lo and (hi is None or s.run_attempts <= hi)
        ]
        attempt_distribution.append(
            AttemptBucket(
                bucket=label,
                stories=len(matching),
                delivered=sum(1 for s in matching if s.outcome == "delivered"),
                stalled=sum(1 for s in matching if s.outcome in {"needs_human", "blocked"}),
            )
        )

    tp_agg = audit.aggregate_throughput(runs) or {}

    effectiveness = EffectivenessMetrics(
        total_stories=total_stories,
        delivered_stories=delivered_count,
        awaiting_merge_stories=len(awaiting_list),
        in_progress_stories=len(in_progress_list),
        needs_human_stories=len(needs_human_list),
        blocked_stories=len(blocked_list),
        total_runs=len(runs),
        total_sub_tasks_rolled_up=total_sub_tasks_rolled_up,
        stories_split_count=sum(1 for s in story_rows if s.sub_task_count > 0 or s.rescopes > 0),
        story_delivery_rate_pct=_pct(delivered_count, resolved_count),
        first_pass_story_rate_pct=_pct(
            sum(1 for s in delivered_list if s.first_pass), delivered_count
        ),
        autonomous_local_story_rate_pct=_pct(
            sum(
                1
                for s in delivered_list
                if s.fallback_unblocks == 0 and s.block_resolutions == 0
            ),
            delivered_count,
        ),
        local_only_story_rate_pct=_pct(
            sum(1 for s in delivered_list if s.provenance_badge == "local_only"), delivered_count
        ),
        needs_human_rate_pct=_pct(
            len(needs_human_list) + len(blocked_list), resolved_count
        ),
        fallback_unblock_story_rate_pct=_pct(
            sum(1 for s in story_rows if s.fallback_unblocks > 0 or s.block_resolutions > 0),
            total_stories,
        ),
        rescope_story_rate_pct=_pct(
            sum(1 for s in story_rows if s.sub_task_count > 0 or s.rescopes > 0), total_stories
        ),
        merge_first_pass_rate_pct=_pct(merge_approvals, merge_total_verdicts),
        effort_basis=effort_basis,
        avg_attempts_per_story=_safe_avg(attempts_vals),
        median_attempts_per_story=_safe_median(attempts_vals),
        max_attempts_per_story=max((s.run_attempts for s in effort_pool), default=0),
        avg_turns_per_story=_safe_avg(turns_vals),
        median_turns_per_story=_safe_median(turns_vals),
        max_turns_per_story=max((s.llm_turns for s in effort_pool), default=0),
        avg_local_turns_per_story=_safe_avg(local_turns_vals),
        avg_frontier_turns_per_story=_safe_avg(frontier_turns_vals),
        avg_rework_rounds_per_story=_safe_avg(rework_vals),
        avg_merge_rounds_per_story=_safe_avg(merge_vals),
        avg_sub_tasks_per_story=_safe_avg(sub_task_vals),
        avg_duration_seconds_per_story=_safe_avg(duration_vals),
        median_duration_seconds_per_story=_safe_median(duration_vals),
        avg_tokens_per_second=float(tp_agg.get("avg_tokens_per_second") or 0.0),
        max_tokens_per_second=float(tp_agg.get("max_tokens_per_second") or 0.0),
        attempt_distribution=attempt_distribution,
    )

    # Cost comparison & token tier metrics
    actual_recorded_cost = recorded_local_cost + recorded_frontier_cost
    actual_frontier_total = recorded_frontier_cost + estimated_unpriced_frontier_cost
    actual_total_cost = recorded_local_cost + actual_frontier_total
    gross_savings_usd = total_parity_cost - actual_total_cost
    net_savings_usd = total_adjusted_frontier_cost - settled_actual_cost
    if actual_recorded_cost <= 0.0:
        billing_mode: Literal["cli_plan", "api", "hybrid"] = "cli_plan"
    elif unpriced_frontier_events == 0:
        billing_mode = "api"
    else:
        billing_mode = "hybrid"

    total_uncached_all = local_uncached + frontier_uncached
    total_llm_calls = local_calls_total + frontier_calls_total
    if total_uncached_all > 0:
        local_share_pct = _pct(local_uncached, total_uncached_all)
        frontier_share_pct = round(100.0 - local_share_pct, 1)
    elif total_llm_calls > 0:
        local_share_pct = _pct(local_calls_total, total_llm_calls)
        frontier_share_pct = round(100.0 - local_share_pct, 1)
    else:
        local_share_pct = 0.0
        frontier_share_pct = 0.0

    stalled_cost_rounded = round(stalled_cost_usd, 6)
    stalled_cost_pct = _pct(stalled_cost_usd, settled_actual_cost if settled_actual_cost > 0 else actual_total_cost)
    stalled_tokens_pct = _pct(stalled_uncached_tokens, total_uncached_all)
    rework_cost_rounded = round(rework_cost_usd, 6)
    rework_cost_pct = _pct(rework_cost_usd, actual_total_cost)
    rework_tokens_pct = _pct(rework_uncached_tokens, total_uncached_all)

    cost_comparison = CostComparisonMetrics(
        billing_mode=billing_mode,
        actual_total_cost_usd=round(actual_total_cost, 6),
        settled_actual_cost_usd=round(settled_actual_cost, 6),
        in_progress_frontier_equiv_cost_usd=round(in_progress_actual_cost, 6),
        actual_recorded_cost_usd=round(actual_recorded_cost, 6),
        actual_local_cost_usd=round(recorded_local_cost, 6),
        actual_frontier_cost_usd=round(actual_frontier_total, 6),
        estimated_unpriced_frontier_cost_usd=round(estimated_unpriced_frontier_cost, 6),
        unpriced_frontier_events=unpriced_frontier_events,
        frontier_token_parity_cost_usd=round(total_parity_cost, 6),
        frontier_adjusted_cost_usd=round(total_adjusted_frontier_cost, 6),
        gross_savings_usd=round(gross_savings_usd, 6),
        gross_savings_pct=_pct(gross_savings_usd, total_parity_cost),
        net_savings_usd=round(net_savings_usd, 6),
        net_savings_pct=_pct(net_savings_usd, total_adjusted_frontier_cost),
        cost_per_delivered_story_usd=(
            round(settled_actual_cost / delivered_count, 6) if delivered_count > 0 else None
        ),
        frontier_cost_per_delivered_story_usd=(
            round(total_adjusted_frontier_cost / delivered_count, 6)
            if delivered_count > 0
            else None
        ),
        wasted_cost_usd=stalled_cost_rounded,
        wasted_cost_pct=stalled_cost_pct,
        wasted_uncached_tokens=stalled_uncached_tokens,
        wasted_tokens_pct=stalled_tokens_pct,
        stalled_cost_usd=stalled_cost_rounded,
        stalled_cost_pct=stalled_cost_pct,
        stalled_uncached_tokens=stalled_uncached_tokens,
        stalled_tokens_pct=stalled_tokens_pct,
        rework_cost_usd=rework_cost_rounded,
        rework_cost_pct=rework_cost_pct,
        rework_uncached_tokens=rework_uncached_tokens,
        rework_tokens_pct=rework_tokens_pct,
    )

    tokens_metrics = TokenTierMetrics(
        local_prompt_tokens=local_prompt,
        local_cached_tokens=local_cached,
        local_completion_tokens=local_completion,
        local_uncached_tokens=local_uncached,
        frontier_prompt_tokens=frontier_prompt,
        frontier_cached_tokens=frontier_cached,
        frontier_completion_tokens=frontier_completion,
        frontier_uncached_tokens=frontier_uncached,
        local_share_pct=local_share_pct,
        frontier_share_pct=frontier_share_pct,
        local_cache_hit_pct=_pct(local_cached, local_prompt),
        frontier_cache_hit_pct=_pct(frontier_cached, frontier_prompt),
        local_calls=local_calls_total,
        frontier_calls=frontier_calls_total,
        deterministic_calls=deterministic_calls_total,
    )

    # Stage friction breakdown ordered by pipeline sequence.
    ordered_stages = [s for s in _STAGE_ORDER if s in stage_stats] + sorted(
        s for s in stage_stats if s not in _STAGE_ORDER
    )
    stage_friction: list[StageFrictionEntry] = []
    for st_key in ordered_stages:
        st = stage_stats[st_key]
        lc = int(st["local_calls"])
        fc = int(st["frontier_calls"])
        dc = int(st["det_calls"])
        tier_primary: Literal["local", "frontier", "mixed", "deterministic"] = (
            "mixed"
            if lc > 0 and fc > 0
            else "frontier"
            if fc > 0
            else "local"
            if lc > 0
            else "deterministic"
            if dc > 0
            else "local"
        )
        stage_friction.append(
            StageFrictionEntry(
                stage=st_key,
                label=_STAGE_LABELS.get(st_key, st_key.replace("_", " ").title()),
                tier_primary=tier_primary,
                total_calls=int(st["total_calls"]),
                pass_calls=int(st["pass_calls"]),
                fail_calls=int(st["fail_calls"]),
                fail_rate_pct=_pct(int(st["fail_calls"]), int(st["total_calls"])),
                uncached_tokens=int(st["uncached_tokens"]),
                actual_cost_usd=round(float(st["actual_cost_usd"]), 6),
                frontier_parity_cost_usd=round(float(st["frontier_parity_cost_usd"]), 6),
            )
        )

    # Role breakdown sorted by frontier parity cost descending.
    role_breakdown: list[RoleBreakdownEntry] = []
    for (role_key, tier_key), r_entry in role_stats.items():
        if tier_key not in {"local", "frontier", "deterministic"}:
            continue
        role_breakdown.append(
            RoleBreakdownEntry(
                role=role_key,
                label=_STAGE_LABELS.get(role_key, role_key.replace("_", " ").title()),
                tier=tier_key,  # type: ignore[arg-type]
                calls=int(r_entry["calls"]),
                fail_calls=int(r_entry["fail_calls"]),
                prompt_tokens=int(r_entry["prompt_tokens"]),
                cached_tokens=int(r_entry["cached_tokens"]),
                completion_tokens=int(r_entry["completion_tokens"]),
                uncached_tokens=int(r_entry["uncached_tokens"]),
                actual_cost_usd=round(float(r_entry["actual_cost_usd"]), 6),
                frontier_parity_cost_usd=round(float(r_entry["frontier_parity_cost_usd"]), 6),
            )
        )
    role_breakdown.sort(key=lambda r: (r.frontier_parity_cost_usd, r.uncached_tokens), reverse=True)

    # Daily chronological timeline for trend charts.
    # When settled stories exist, accumulate settled spend on each run's day and delivered
    # Frontier baseline value on each story's completion day so the cumulative chart reconciles
    # exactly with `cost_comparison.settled_actual_cost_usd` and `net_savings_usd`.
    has_settled_runs = bool(settled_run_ids)
    daily_map: dict[str, dict[str, Any]] = {}
    for run in reversed(runs):
        dt = _parse_iso_dt(run.started_at) or _parse_iso_dt(run.finished_at) or now
        day_key = dt.strftime("%Y-%m-%d")
        rm = run_metrics[run.run_id]
        bucket = daily_map.setdefault(
            day_key,
            {
                "runs": 0,
                "merged_runs": 0,
                "rework_runs": 0,
                "failed_runs": 0,
                "actual_cost_usd": 0.0,
                "frontier_adjusted_cost_usd": 0.0,
                "frontier_parity_cost_usd": 0.0,
                "local_uncached_tokens": 0,
                "frontier_uncached_tokens": 0,
            },
        )
        bucket["runs"] += 1
        if run.final_status == StatusLabel.DONE:
            bucket["merged_runs"] += 1
        elif run.final_status == StatusLabel.CHANGES_REQUESTED or run.is_rework:
            bucket["rework_runs"] += 1
        elif run.final_status in {StatusLabel.NEEDS_HUMAN, StatusLabel.BLOCKED}:
            bucket["failed_runs"] += 1

        if not has_settled_runs or run.run_id in settled_run_ids:
            bucket["actual_cost_usd"] += float(rm["actual_cost"])
        bucket["frontier_parity_cost_usd"] += float(rm["parity_cost"])
        bucket["local_uncached_tokens"] += int(rm["local_uncached"])
        bucket["frontier_uncached_tokens"] += int(rm["frontier_uncached"])

    for story in story_rows:
        if story.frontier_adjusted_cost_usd <= 0:
            continue
        dt = _parse_iso_dt(story.last_activity_at) or now
        day_key = dt.strftime("%Y-%m-%d")
        bucket = daily_map.setdefault(
            day_key,
            {
                "runs": 0,
                "merged_runs": 0,
                "rework_runs": 0,
                "failed_runs": 0,
                "actual_cost_usd": 0.0,
                "frontier_adjusted_cost_usd": 0.0,
                "frontier_parity_cost_usd": 0.0,
                "local_uncached_tokens": 0,
                "frontier_uncached_tokens": 0,
            },
        )
        bucket["frontier_adjusted_cost_usd"] += float(story.frontier_adjusted_cost_usd)

    timeline: list[TimelinePoint] = []
    cum_actual = 0.0
    cum_frontier_adj = 0.0
    for day_key in sorted(daily_map.keys()):
        d = daily_map[day_key]
        cum_actual += float(d["actual_cost_usd"])
        cum_frontier_adj += float(d["frontier_adjusted_cost_usd"])
        timeline.append(
            TimelinePoint(
                date=day_key,
                runs=int(d["runs"]),
                merged_runs=int(d["merged_runs"]),
                rework_runs=int(d["rework_runs"]),
                failed_runs=int(d["failed_runs"]),
                actual_cost_usd=round(float(d["actual_cost_usd"]), 6),
                frontier_adjusted_cost_usd=round(float(d["frontier_adjusted_cost_usd"]), 6),
                frontier_parity_cost_usd=round(float(d["frontier_parity_cost_usd"]), 6),
                cumulative_actual_cost_usd=round(cum_actual, 6),
                cumulative_frontier_adjusted_cost_usd=round(cum_frontier_adj, 6),
                local_uncached_tokens=int(d["local_uncached_tokens"]),
                frontier_uncached_tokens=int(d["frontier_uncached_tokens"]),
            )
        )

    # Multi-repo comparison summary (especially informative when scope="all").
    stories_by_repo: dict[str, list[UserStoryRow]] = {}
    for s in story_rows:
        stories_by_repo.setdefault(s.target_repo or "(unknown)", []).append(s)

    repo_rows: list[RepoSummaryRow] = []
    for repo_name, r_stories in stories_by_repo.items():
        r_delivered = [s for s in r_stories if s.outcome == "delivered"]
        r_resolved = len(r_delivered) + sum(
            1 for s in r_stories if s.outcome in {"needs_human", "blocked"}
        )
        r_pool = r_delivered if r_delivered else r_stories
        r_settled_stories = [s for s in r_stories if s.outcome != "in_progress"]
        r_settled_actual = sum(s.actual_cost_usd for s in r_settled_stories)
        r_display_actual = (
            r_settled_actual
            if r_settled_stories
            else sum(s.actual_cost_usd for s in r_stories)
        )
        r_adj = sum(s.frontier_adjusted_cost_usd for s in r_stories)
        r_loc_tok = sum(s.local_uncached_tokens for s in r_stories)
        r_fr_tok = sum(s.frontier_uncached_tokens for s in r_stories)
        repo_rows.append(
            RepoSummaryRow(
                target_repo=repo_name,
                stories=len(r_stories),
                delivered_stories=len(r_delivered),
                delivery_rate_pct=_pct(len(r_delivered), r_resolved),
                avg_attempts_per_story=_safe_avg([float(s.run_attempts) for s in r_pool]),
                avg_turns_per_story=_safe_avg([float(s.llm_turns) for s in r_pool]),
                actual_cost_usd=round(r_display_actual, 6),
                frontier_adjusted_cost_usd=round(r_adj, 6),
                net_savings_usd=round(r_adj - r_settled_actual, 6),
                local_share_pct=_pct(r_loc_tok, r_loc_tok + r_fr_tok),
            )
        )
    repo_rows.sort(key=lambda r: (r.stories, r.net_savings_usd), reverse=True)

    verdict = _synthesize_verdict(effectiveness, cost_comparison, tokens_metrics)

    return DashboardPayload(
        generated_at=now.isoformat(),
        scope=scope,
        target_repo=target_repo,
        days=clamped_days,
        benchmark=benchmark,
        available_benchmarks=list(FRONTIER_BENCHMARKS),
        frontier_efficiency=clamped_efficiency,
        verdict=verdict,
        cost_comparison=cost_comparison,
        tokens=tokens_metrics,
        effectiveness=effectiveness,
        stage_friction=stage_friction,
        role_breakdown=role_breakdown,
        timeline=timeline,
        stories=story_rows,
        repos=repo_rows,
    )
