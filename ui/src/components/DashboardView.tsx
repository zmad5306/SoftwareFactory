import {
  Activity,
  AlertTriangle,
  ArrowDownRight,
  ArrowUpRight,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Cpu,
  DollarSign,
  ExternalLink,
  GitBranch,
  History,
  KanbanSquare,
  Layers,
  RefreshCw,
  Repeat,
  ShieldAlert,
  Sparkles,
  TrendingDown,
  TrendingUp,
  XCircle,
} from 'lucide-react'
import { Fragment, memo, useCallback, useEffect, useMemo, useState } from 'react'
import { api } from '../api'
import {
  buildIterationSummary,
  formatProvenanceBadge,
  formatRelativeTime,
  formatTokens,
  formatTps,
} from '../format'
import type {
  BoardPayload,
  DashboardPayload,
  DashboardTone,
  OverviewPayload,
  RuntimeState,
  StoryOutcome,
  TimelinePoint,
  UserStoryRow,
} from '../types'

import { EdgeDock, type EdgeDockTab } from './EdgeDock'

interface DashboardViewProps {
  overview: OverviewPayload
  board: BoardPayload
  runtime: RuntimeState
  activeRepo: string
  refreshToken: number
  onSelectIssue: (issueNumber: number) => void
  onInspectRun: (runId: string) => void
  onNavigateBoard: () => void
  onNavigateMonitor: () => void
  onNavigateAudit?: () => void
  onNavigateHistory: () => void
  onRunNext: () => void
  busyAction: boolean
}

type StoryFilter = 'all' | 'delivered' | 'drag' | 'split' | 'negative_roi'
type StorySort = 'recent' | 'attempts' | 'turns' | 'savings' | 'worst_roi'
type DashDockTab = 'stories' | 'roles' | 'repos'

const EFFICIENCY_PRESETS = [
  { value: 0.65, label: '65%', hint: '65% Realistic: assumes Frontier cloud solves delivered stories in 35% fewer tokens than local models, with $0 credit for stalled stories.' },
  { value: 0.4, label: '40%', hint: '40% Strict stress test: assumes Frontier cloud needs 60% fewer tokens than local models, with $0 credit for stalled stories.' },
  { value: 1.0, label: '100%', hint: '100% Parity: 1:1 token-volume comparison on delivered stories (still $0 credit for stalled/failed stories).' },
] as const

const DAY_PRESETS = [
  { value: 7, label: '7d' },
  { value: 30, label: '30d' },
  { value: 90, label: '90d' },
  { value: 0, label: 'All' },
] as const

function fmtMoney(usd: number): string {
  const abs = Math.abs(usd)
  if (abs === 0) return '$0.00'
  if (abs < 0.01) return `$${abs.toFixed(4)}`
  if (abs < 10) return `$${abs.toFixed(2)}`
  return `$${abs.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

function fmtSignedMoney(usd: number): string {
  if (Math.abs(usd) < 0.00005) return '$0.00'
  return `${usd >= 0 ? '+' : '-'}${fmtMoney(usd)}`
}

function fmtDurationSecs(secs: number): string {
  if (!Number.isFinite(secs) || secs <= 0) return '—'
  if (secs < 60) return `${Math.round(secs)}s`
  const mins = Math.floor(secs / 60)
  const rem = Math.round(secs % 60)
  if (mins < 60) return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`
  const hrs = Math.floor(mins / 60)
  const remMins = mins % 60
  return remMins > 0 ? `${hrs}h ${remMins}m` : `${hrs}h`
}

function outcomeMeta(outcome: StoryOutcome, firstPass: boolean): { label: string; tone: DashboardTone | 'cobalt' | 'teal' } {
  if (outcome === 'delivered') {
    return firstPass
      ? { label: 'Delivered · 1st pass', tone: 'emerald' }
      : { label: 'Delivered', tone: 'emerald' }
  }
  if (outcome === 'awaiting_merge') return { label: 'Ready to merge', tone: 'teal' }
  if (outcome === 'in_progress') return { label: 'In progress', tone: 'cobalt' }
  if (outcome === 'blocked') return { label: 'Blocked', tone: 'amber' }
  return { label: 'Needs human', tone: 'crimson' }
}

function readStored<T>(key: string, fallback: T): T {
  try {
    const raw = window.localStorage.getItem(key)
    if (!raw) return fallback
    return JSON.parse(raw) as T
  } catch {
    return fallback
  }
}

function SpendComparisonChart({
  timeline,
  actualTotal,
  frontierAdjustedTotal,
  frontierParityTotal,
  benchmarkLabel,
  efficiencyPct,
  isCliPlan,
}: {
  timeline: TimelinePoint[]
  actualTotal: number
  frontierAdjustedTotal: number
  frontierParityTotal: number
  benchmarkLabel: string
  efficiencyPct: number
  isCliPlan: boolean
}) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)

  if (timeline.length === 0) {
    return (
      <div className="dash-chart-empty">
        No run usage recorded in this window yet.
      </div>
    )
  }

  // If all activity occurred on a single day, show a clean horizontal bar comparison
  // instead of a degenerate 1-point line.
  if (timeline.length === 1) {
    const maxVal = Math.max(actualTotal, frontierAdjustedTotal, frontierParityTotal, 0.0001)
    const rows = [
      {
        label: isCliPlan ? 'Frontier CLI usage (API-equiv.)' : 'VibeFab actual spend',
        value: actualTotal,
        pct: Math.min(100, (actualTotal / maxVal) * 100),
        tone:
          frontierAdjustedTotal > 0 && actualTotal > frontierAdjustedTotal
            ? 'crimson'
            : isCliPlan
              ? 'amber'
              : 'emerald',
        sub: isCliPlan
          ? '$0.00 billed (personal CLI plan) — API-equivalent estimate of Frontier calls'
          : 'Local + Frontier cloud spend',
      },
      {
        label: `${benchmarkLabel} (${efficiencyPct}% realistic)`,
        value: frontierAdjustedTotal,
        pct: Math.min(100, (frontierAdjustedTotal / maxVal) * 100),
        tone: 'cobalt',
        sub: 'Settled delivered stories only, efficiency-adjusted',
      },
      {
        label: `${benchmarkLabel} (100% token parity)`,
        value: frontierParityTotal,
        pct: Math.min(100, (frontierParityTotal / maxVal) * 100),
        tone: 'slate',
        sub: 'If all local + Frontier tokens ran on cloud API',
      },
    ]

    return (
      <div className="dash-single-day-bars">
        {rows.map((row) => (
          <div key={row.label} className="dash-bar-row">
            <div className="dash-bar-row-head">
              <div>
                <div className="dash-bar-row-label">{row.label}</div>
                <div className="dash-bar-row-sub">{row.sub}</div>
              </div>
              <span className="mono dash-bar-row-val">{fmtMoney(row.value)}</span>
            </div>
            <div className="dash-bar-track">
              <div
                className={`dash-bar-fill tone-${row.tone}`}
                style={{ width: `${Math.max(row.value > 0 ? 3 : 0, row.pct)}%` }}
              />
            </div>
          </div>
        ))}
        <div className="dash-chart-footnote">
          Showing single-day comparison for <span className="mono">{timeline[0].date}</span>. Multi-day cumulative curves appear automatically once runs span 2+ days.
        </div>
      </div>
    )
  }

  const width = 520
  const height = 200
  const padL = 52
  const padR = 16
  const padT = 16
  const padB = 28
  const plotW = width - padL - padR
  const plotH = height - padT - padB

  const maxY = Math.max(
    0.01,
    ...timeline.map((p) =>
      Math.max(p.cumulative_actual_cost_usd, p.cumulative_frontier_adjusted_cost_usd),
    ),
  ) * 1.12

  const xFor = (i: number) =>
    padL + (timeline.length <= 1 ? plotW / 2 : (i / (timeline.length - 1)) * plotW)
  const yFor = (val: number) => padT + plotH - (Math.max(0, val) / maxY) * plotH

  const frontierPts = timeline.map((p, i) => `${xFor(i).toFixed(1)},${yFor(p.cumulative_frontier_adjusted_cost_usd).toFixed(1)}`)
  const actualPts = timeline.map((p, i) => `${xFor(i).toFixed(1)},${yFor(p.cumulative_actual_cost_usd).toFixed(1)}`)

  const frontierPath = frontierPts.map((pt, i) => `${i === 0 ? 'M' : 'L'} ${pt}`).join(' ')
  const actualPath = actualPts.map((pt, i) => `${i === 0 ? 'M' : 'L'} ${pt}`).join(' ')

  // Shaded area between Frontier baseline and Actual spend
  const bandPath = `${frontierPath} ${[...actualPts].reverse().map((pt) => `L ${pt}`).join(' ')} Z`
  const savingOverall = frontierAdjustedTotal >= actualTotal

  const yTicks = [0, 0.5, 1].map((frac) => ({
    frac,
    val: maxY * frac,
    y: yFor(maxY * frac),
  }))

  const activePoint = hoverIdx !== null ? timeline[hoverIdx] : timeline[timeline.length - 1]
  const activeGap = activePoint.cumulative_frontier_adjusted_cost_usd - activePoint.cumulative_actual_cost_usd

  return (
    <div className="dash-svg-chart-wrap">
      <div className="dash-chart-legend">
        <span className="dash-legend-item">
          <i className="dash-legend-swatch dashed cobalt" />
          Est. {benchmarkLabel} ({efficiencyPct}%)
        </span>
        <span className="dash-legend-item">
          <i className={`dash-legend-swatch solid ${savingOverall ? 'emerald' : 'crimson'}`} />
          {isCliPlan ? 'Frontier CLI (API-equiv.)' : 'VibeFab actual spend'}
        </span>
        <span className="dash-legend-readout mono">
          {activePoint.date}: {fmtMoney(activePoint.cumulative_actual_cost_usd)} vs{' '}
          {fmtMoney(activePoint.cumulative_frontier_adjusted_cost_usd)} (
          <strong className={activeGap >= 0 ? 'dash-text-emerald' : 'dash-text-crimson'}>
            {fmtSignedMoney(activeGap)}
          </strong>
          )
        </span>
      </div>

      <svg
        viewBox={`0 0 ${width} ${height}`}
        className="dash-svg-chart"
        role="img"
        aria-label="Cumulative actual spend versus Frontier cloud baseline over time"
        onMouseLeave={() => setHoverIdx(null)}
      >
        {yTicks.map((t) => (
          <g key={t.frac}>
            <line
              x1={padL}
              y1={t.y}
              x2={width - padR}
              y2={t.y}
              className="dash-grid-line"
            />
            <text x={padL - 8} y={t.y + 4} textAnchor="end" className="dash-axis-label">
              {fmtMoney(t.val)}
            </text>
          </g>
        ))}

        <path
          d={bandPath}
          className={savingOverall ? 'dash-band-emerald' : 'dash-band-crimson'}
        />
        <path d={frontierPath} className="dash-line-frontier" />
        <path
          d={actualPath}
          className={savingOverall ? 'dash-line-actual-emerald' : 'dash-line-actual-crimson'}
        />

        {timeline.map((pt, i) => {
          const cx = xFor(i)
          const cyA = yFor(pt.cumulative_actual_cost_usd)
          const cyF = yFor(pt.cumulative_frontier_adjusted_cost_usd)
          const isHovered = hoverIdx === i
          const showXLabel =
            i === 0 ||
            i === timeline.length - 1 ||
            (timeline.length > 4 && i === Math.floor(timeline.length / 2))
          return (
            <g key={pt.date}>
              {isHovered && (
                <line
                  x1={cx}
                  y1={padT}
                  x2={cx}
                  y2={height - padB}
                  className="dash-hover-guide"
                />
              )}
              <circle
                cx={cx}
                cy={cyF}
                r={isHovered ? 4 : 2.5}
                className="dash-dot-frontier"
              />
              <circle
                cx={cx}
                cy={cyA}
                r={isHovered ? 4.5 : 2.8}
                className={savingOverall ? 'dash-dot-emerald' : 'dash-dot-crimson'}
              />
              {showXLabel && (
                <text
                  x={cx}
                  y={height - 8}
                  textAnchor={i === 0 ? 'start' : i === timeline.length - 1 ? 'end' : 'middle'}
                  className="dash-axis-label"
                >
                  {pt.date.slice(5)}
                </text>
              )}
              <rect
                x={cx - plotW / Math.max(2, timeline.length * 2)}
                y={padT}
                width={plotW / Math.max(1, timeline.length)}
                height={plotH}
                fill="transparent"
                onMouseEnter={() => setHoverIdx(i)}
              />
            </g>
          )
        })}
      </svg>
    </div>
  )
}

export const DashboardView = memo(function DashboardView({
  overview,
  board,
  runtime,
  activeRepo,
  refreshToken,
  onSelectIssue,
  onInspectRun,
  onNavigateBoard,
  onNavigateMonitor,
  onNavigateAudit,
  onNavigateHistory,
  onRunNext,
  busyAction,
}: DashboardViewProps) {
  const [scope, setScope] = useState<'repo' | 'all'>(() =>
    readStored<'repo' | 'all'>('vf-dash-scope', 'repo'),
  )
  const [days, setDays] = useState<number>(() => readStored<number>('vf-dash-days', 30))
  const [benchmark, setBenchmark] = useState<string>(() =>
    readStored<string>('vf-dash-benchmark', 'claude-sonnet-4-6'),
  )
  const [frontierEfficiency, setFrontierEfficiency] = useState<number>(() =>
    readStored<number>('vf-dash-efficiency', 0.65),
  )

  const [data, setData] = useState<DashboardPayload | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const [storyFilter, setStoryFilter] = useState<StoryFilter>('all')
  const [storySort, setStorySort] = useState<StorySort>('recent')
  const [expandedStories, setExpandedStories] = useState<Record<string, boolean>>({})
  const [activeDock, setActiveDock] = useState<DashDockTab | null>(null)

  const toggleDock = useCallback((tab: DashDockTab) => {
    setActiveDock((prev) => (prev === tab ? null : tab))
  }, [])

  useEffect(() => {
    try {
      window.localStorage.setItem('vf-dash-scope', JSON.stringify(scope))
      window.localStorage.setItem('vf-dash-days', JSON.stringify(days))
      window.localStorage.setItem('vf-dash-benchmark', JSON.stringify(benchmark))
      window.localStorage.setItem('vf-dash-efficiency', JSON.stringify(frontierEfficiency))
    } catch {
      // ignore storage quota errors
    }
  }, [scope, days, benchmark, frontierEfficiency])

  const [manualReloadTick, setManualReloadTick] = useState(0)

  const loadDashboard = useCallback(() => {
    setLoading(true)
    setError(null)
    setManualReloadTick((t) => t + 1)
  }, [])

  useEffect(() => {
    let active = true
    api
      .getDashboard({
        scope,
        days,
        benchmark,
        frontierEfficiency,
      })
      .then((payload) => {
        if (!active) return
        setData(payload)
        setError(null)
        setLoading(false)
      })
      .catch((err) => {
        if (!active) return
        setError(err instanceof Error ? err.message : 'Failed to load dashboard metrics.')
        setLoading(false)
      })
    return () => {
      active = false
    }
  }, [scope, days, benchmark, frontierEfficiency, activeRepo, refreshToken, manualReloadTick])

  const filteredStories = useMemo(() => {
    if (!data) return []
    const base = data.stories.filter((s) => {
      if (storyFilter === 'delivered') return s.outcome === 'delivered'
      if (storyFilter === 'drag') {
        return (
          s.outcome === 'needs_human' ||
          s.outcome === 'blocked' ||
          s.run_attempts >= 2 ||
          s.fallback_unblocks > 0 ||
          (s.block_resolutions ?? 0) > 0
        )
      }
      if (storyFilter === 'split') return s.sub_task_count > 0 || s.rescopes > 0
      if (storyFilter === 'negative_roi') return s.net_savings_usd < 0
      return true
    })

    const copy = [...base]
    if (storySort === 'attempts') {
      copy.sort((a, b) => b.run_attempts - a.run_attempts || b.llm_turns - a.llm_turns)
    } else if (storySort === 'turns') {
      copy.sort((a, b) => b.llm_turns - a.llm_turns || b.run_attempts - a.run_attempts)
    } else if (storySort === 'savings') {
      copy.sort((a, b) => b.net_savings_usd - a.net_savings_usd)
    } else if (storySort === 'worst_roi') {
      copy.sort((a, b) => a.net_savings_usd - b.net_savings_usd)
    } else {
      copy.sort((a, b) => b.last_activity_at.localeCompare(a.last_activity_at))
    }
    return copy
  }, [data, storyFilter, storySort])

  const toggleExpandStory = (key: string) => {
    setExpandedStories((prev) => ({ ...prev, [key]: !prev[key] }))
  }

  const healthAlerts = overview.factory_health?.alerts ?? []
  const eff = data?.effectiveness
  const cost = data?.cost_comparison
  const tok = data?.tokens
  const verdict = data?.verdict
  const efficiencyPct = Math.round(frontierEfficiency * 100)

  const isCliPlan = Boolean(
    cost &&
      (cost.billing_mode === 'cli_plan' ||
        (cost.actual_recorded_cost_usd === 0 && cost.unpriced_frontier_events > 0)),
  )

  const maxAttemptBucketStories = useMemo(() => {
    if (!eff) return 1
    return Math.max(1, ...eff.attempt_distribution.map((b) => b.stories))
  }, [eff])

  const openStoryIssue = (row: UserStoryRow) => {
    if (scope === 'repo' || row.target_repo.toLowerCase() === activeRepo.toLowerCase()) {
      onSelectIssue(row.story_number)
    } else {
      onInspectRun(row.latest_run_id)
    }
  }

  const renderStoriesDock = () =>
    data ? (
      <div className="cockpit-dock-stack">
        <div className="dash-ledger-controls">
          <div className="dash-filter-pills" role="group" aria-label="Filter User Stories">
            {(
              [
                ['all', 'All'],
                ['delivered', 'Delivered'],
                ['drag', 'Multi-attempt / Stalled'],
                ['split', 'Split'],
                ['negative_roi', 'Negative ROI'],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                className={`dash-pill-btn ${storyFilter === key ? 'active' : ''}`}
                onClick={() => setStoryFilter(key)}
              >
                {label}
              </button>
            ))}
          </div>

          <label className="dash-select-wrap">
            <span className="dash-select-label">Sort</span>
            <select
              className="dash-select"
              value={storySort}
              onChange={(e) => setStorySort(e.target.value as StorySort)}
            >
              <option value="recent">Most recent</option>
              <option value="attempts">Most attempts</option>
              <option value="turns">Most LLM turns</option>
              <option value="savings">Biggest savings</option>
              <option value="worst_roi">Worst ROI / drag</option>
            </select>
          </label>
        </div>

        {filteredStories.length === 0 ? (
          <div className="dash-chart-empty">
            {data.stories.length === 0
              ? 'No User Story runs recorded in this window yet.'
              : 'No User Stories match the current filter.'}
          </div>
        ) : (
          <div className="dash-table-scroll cockpit-dock-scroll">
            <table className="dash-table dash-story-table">
              <thead>
                <tr>
                  <th>User Story</th>
                  <th>Outcome</th>
                  <th className="num">Attempts</th>
                  <th className="num">Rounds</th>
                  <th className="num">Turns</th>
                  <th className="num">Time</th>
                  <th className="num">Local %</th>
                  <th className="num">Actual / Fr.</th>
                  <th className="num">Net Savings</th>
                  <th className="num">Run</th>
                </tr>
              </thead>
              <tbody>
                {filteredStories.map((story) => {
                  const rowKey = `${story.target_repo}#${story.story_number}`
                  const hasSubs = story.sub_tasks.length > 0
                  const expanded = Boolean(expandedStories[rowKey])
                  const om = outcomeMeta(story.outcome, story.first_pass)
                  const provMeta = formatProvenanceBadge(story.provenance_badge)
                  return (
                    <Fragment key={rowKey}>
                      <tr className={story.net_savings_usd < 0 ? 'dash-row-negative' : ''}>
                        <td>
                          <div className="dash-story-cell">
                            {hasSubs ? (
                              <button
                                type="button"
                                className="dash-expand-btn"
                                onClick={() => toggleExpandStory(rowKey)}
                                aria-expanded={expanded}
                                title={
                                  expanded
                                    ? 'Hide rolled-up sub-tasks'
                                    : 'Show rolled-up sub-tasks'
                                }
                              >
                                {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                              </button>
                            ) : (
                              <span className="dash-expand-spacer" />
                            )}
                            <div className="dash-story-title-wrap">
                              <button
                                type="button"
                                className="dash-story-link"
                                onClick={() => openStoryIssue(story)}
                              >
                                <span className="mono dash-story-num">#{story.story_number}</span>
                                <span>{story.title}</span>
                              </button>
                              <div className="dash-story-submeta">
                                {scope === 'all' && story.target_repo && (
                                  <span className="mono dash-repo-tag">{story.target_repo}</span>
                                )}
                                <span
                                  className={`badge badge-${provMeta.tone}`}
                                  title={provMeta.description}
                                >
                                  {provMeta.label}
                                </span>
                                {hasSubs && (
                                  <button
                                    type="button"
                                    className="badge badge-teal dash-clickable-badge mono"
                                    onClick={() => toggleExpandStory(rowKey)}
                                  >
                                    <GitBranch size={10} />
                                    {story.sub_task_count} sub
                                  </button>
                                )}
                                <span className="mono dash-muted-xs">
                                  {formatRelativeTime(story.last_activity_at)}
                                </span>
                              </div>
                            </div>
                          </div>
                        </td>
                        <td>
                          <span className={`badge badge-${om.tone}`}>
                            {story.outcome === 'delivered' ? (
                              <CheckCircle2 size={11} />
                            ) : story.outcome === 'needs_human' ? (
                              <XCircle size={11} />
                            ) : (
                              <Clock size={11} />
                            )}
                            {om.label}
                          </span>
                        </td>
                        <td className="num mono">
                          <strong>{story.run_attempts}</strong>
                        </td>
                        <td className="num mono" title="Rework rounds / Merge gate rounds">
                          <span>{story.rework_rounds} rw</span>
                          <span className="dash-muted-xs"> · {story.merge_rounds} mrg</span>
                        </td>
                        <td className="num mono" title="Total LLM turns (Local / Frontier)">
                          <strong>{story.llm_turns}</strong>
                          <span className="dash-muted-xs">
                            {' '}
                            ({story.local_turns}L/{story.frontier_turns}F)
                          </span>
                        </td>
                        <td className="num mono">{fmtDurationSecs(story.duration_seconds)}</td>
                        <td className="num mono">{story.local_share_pct.toFixed(0)}%</td>
                        <td className="num mono">
                          <span>{fmtMoney(story.actual_cost_usd)}</span>
                          <span className="dash-muted-xs">
                            {' '}
                            / {fmtMoney(story.frontier_adjusted_cost_usd)}
                          </span>
                        </td>
                        <td className="num mono">
                          {story.outcome === 'in_progress' ? (
                            <span className="dash-muted-xs">In progress</span>
                          ) : (
                            <strong
                              className={
                                story.net_savings_usd > 0
                                  ? 'dash-text-emerald'
                                  : story.net_savings_usd < 0
                                    ? 'dash-text-crimson'
                                    : ''
                              }
                            >
                              {fmtSignedMoney(story.net_savings_usd)}
                            </strong>
                          )}
                        </td>
                        <td className="num">
                          <button
                            type="button"
                            className="btn btn-sm btn-ghost"
                            onClick={() => onInspectRun(story.latest_run_id)}
                            title="Inspect latest run in Run History"
                          >
                            <ExternalLink size={12} />
                          </button>
                        </td>
                      </tr>

                      {hasSubs &&
                        expanded &&
                        story.sub_tasks.map((sub) => (
                          <tr
                            key={`${rowKey}-sub-${sub.issue_number}`}
                            className="dash-subtask-row"
                          >
                            <td>
                              <div className="dash-subtask-cell">
                                <span className="dash-subtask-branch">└</span>
                                <button
                                  type="button"
                                  className="dash-story-link"
                                  onClick={() => onSelectIssue(sub.issue_number)}
                                >
                                  <span className="mono dash-story-num">#{sub.issue_number}</span>
                                  <span>{sub.title}</span>
                                </button>
                                <span className="badge badge-slate">sub-task</span>
                              </div>
                            </td>
                            <td>
                              <span className="badge badge-slate mono">
                                {sub.latest_status.replace(/^status:/, '')}
                              </span>
                            </td>
                            <td className="num mono">{sub.run_attempts}</td>
                            <td className="num mono">
                              {sub.rework_rounds} rw · {sub.merge_rounds} mrg
                            </td>
                            <td className="num mono">
                              {sub.llm_turns} ({sub.local_turns}L/{sub.frontier_turns}F)
                            </td>
                            <td className="num mono">{fmtDurationSecs(sub.duration_seconds)}</td>
                            <td className="num mono">—</td>
                            <td className="num mono">{fmtMoney(sub.actual_cost_usd)}</td>
                            <td className="num mono dash-muted-xs">rolled up</td>
                            <td className="num">
                              <button
                                type="button"
                                className="btn btn-sm btn-ghost"
                                onClick={() => onInspectRun(sub.latest_run_id)}
                                title="Inspect sub-task run"
                              >
                                <ExternalLink size={12} />
                              </button>
                            </td>
                          </tr>
                        ))}
                    </Fragment>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    ) : null

  const renderRolesDock = () =>
    data ? (
      <div className="cockpit-dock-scroll">
        {data.role_breakdown.length === 0 ? (
          <div className="dash-chart-empty">No role token usage recorded yet.</div>
        ) : (
          <div className="dash-table-scroll">
            <table className="dash-table">
              <thead>
                <tr>
                  <th>Role</th>
                  <th>Tier</th>
                  <th className="num">Calls</th>
                  <th className="num">Uncached</th>
                  <th className="num">
                    {cost?.billing_mode === 'cli_plan' ? 'CLI equiv.' : 'Actual'}
                  </th>
                  <th className="num">Frontier eq.</th>
                </tr>
              </thead>
              <tbody>
                {data.role_breakdown.map((r) => (
                  <tr key={`${r.role}-${r.tier}`}>
                    <td>
                      <strong>{r.label}</strong>
                    </td>
                    <td>
                      <span
                        className={`badge badge-${
                          r.tier === 'frontier'
                            ? 'cobalt'
                            : r.tier === 'deterministic'
                              ? 'slate'
                              : 'emerald'
                        }`}
                      >
                        {r.tier}
                      </span>
                    </td>
                    <td className="num mono">
                      {r.calls}
                      {r.fail_calls > 0 && (
                        <span className="dash-text-amber"> ({r.fail_calls}✗)</span>
                      )}
                    </td>
                    <td className="num mono">{formatTokens(r.uncached_tokens)}</td>
                    <td className="num mono">{fmtMoney(r.actual_cost_usd)}</td>
                    <td className="num mono">{fmtMoney(r.frontier_parity_cost_usd)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    ) : null

  const renderReposDock = () =>
    data ? (
      <div className="cockpit-dock-scroll">
        {data.repos.length === 0 ? (
          <div className="dash-chart-empty">No repository breakdown available for this window.</div>
        ) : (
          <div className="dash-table-scroll">
            <table className="dash-table">
              <thead>
                <tr>
                  <th>Repository</th>
                  <th className="num">Stories</th>
                  <th className="num">Delivery %</th>
                  <th className="num">Avg Att.</th>
                  <th className="num">Avg Turns</th>
                  <th className="num">Local %</th>
                  <th className="num">Actual</th>
                  <th className="num">Est. Frontier</th>
                  <th className="num">Net Savings</th>
                </tr>
              </thead>
              <tbody>
                {data.repos.map((r) => (
                  <tr key={r.target_repo}>
                    <td className="mono">
                      <strong>{r.target_repo}</strong>
                    </td>
                    <td className="num mono">
                      {r.delivered_stories}/{r.stories}
                    </td>
                    <td className="num mono">{r.delivery_rate_pct.toFixed(0)}%</td>
                    <td className="num mono">{r.avg_attempts_per_story.toFixed(1)}</td>
                    <td className="num mono">{r.avg_turns_per_story.toFixed(1)}</td>
                    <td className="num mono">{r.local_share_pct.toFixed(0)}%</td>
                    <td className="num mono">{fmtMoney(r.actual_cost_usd)}</td>
                    <td className="num mono">{fmtMoney(r.frontier_adjusted_cost_usd)}</td>
                    <td className="num mono">
                      <strong
                        className={
                          r.net_savings_usd > 0
                            ? 'dash-text-emerald'
                            : r.net_savings_usd < 0
                              ? 'dash-text-crimson'
                              : ''
                        }
                      >
                        {fmtSignedMoney(r.net_savings_usd)}
                      </strong>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    ) : null

  const dockTabs: EdgeDockTab<DashDockTab>[] = [
    {
      id: 'stories',
      buttonId: 'btn-dash-stories-dock',
      label: 'Stories',
      title: 'User Stories — Attempts, Turns, Rounds & ROI',
      panelTitle: `User Stories Ledger (${filteredStories.length})`,
      panelAriaLabel: 'User Stories effort and ROI ledger',
      icon: <History size={13} />,
      count: data?.stories.length ?? 0,
      headerRight: (
        <button type="button" className="btn btn-sm" onClick={onNavigateHistory}>
          Full Run History
        </button>
      ),
      render: renderStoriesDock,
    },
    {
      id: 'roles',
      buttonId: 'btn-dash-roles-dock',
      label: 'Roles',
      title: 'Token & Cost Savings by Role',
      panelTitle: 'Token & Cost Savings by Role',
      panelAriaLabel: 'Token and cost savings by role',
      icon: <Activity size={13} />,
      count: data?.role_breakdown.length ?? 0,
      headerRight: data ? (
        <span className="mono dash-panel-meta">
          {data.tokens.local_calls}L · {data.tokens.frontier_calls}F calls
        </span>
      ) : undefined,
      render: renderRolesDock,
    },
    {
      id: 'repos',
      buttonId: 'btn-dash-repos-dock',
      label: 'Repos',
      title: 'Effectiveness & Savings by Repository',
      panelTitle: 'Effectiveness & Savings by Repository',
      panelAriaLabel: 'Effectiveness and savings by repository',
      icon: <GitBranch size={13} />,
      count: data?.repos.length ?? 0,
      muted: (data?.repos.length ?? 0) <= 1,
      headerRight: data ? (
        <span className="mono dash-panel-meta">{data.repos.length} repos</span>
      ) : undefined,
      render: renderReposDock,
    },
  ]

  return (
    <section
      className="cockpit-shell cockpit-viewport-shell"
      id="dashboard-view"
      aria-label="Effectiveness and cloud cost savings dashboard"
    >
      <div className="cockpit-cluster cockpit-dash-frame">
        {/* Band 1: Header, Verdict & Modeling Controls */}
        <header className="cockpit-annunciator-bar">
          <div className="cockpit-annunciator-row1">
            <div className="cockpit-identity">
              <strong className="cockpit-issue-title">Effectiveness &amp; Cloud Savings</strong>
              {verdict && (
                <span className={`badge badge-${verdict.tone}`} title={verdict.detail}>
                  {verdict.tone === 'emerald' ? (
                    <TrendingUp size={11} />
                  ) : verdict.tone === 'crimson' ? (
                    <TrendingDown size={11} />
                  ) : (
                    <AlertTriangle size={11} />
                  )}
                  {verdict.label}
                </span>
              )}
              {healthAlerts.length > 0 && (
                <button
                  type="button"
                  className={`badge badge-${overview.factory_health?.status === 'critical' ? 'crimson' : 'amber'} dash-clickable-badge`}
                  onClick={onNavigateAudit ?? onNavigateMonitor}
                  title="Open Audit to inspect systemic factory health alerts"
                >
                  <ShieldAlert size={11} />
                  {healthAlerts.length} Health {healthAlerts.length === 1 ? 'alert' : 'alerts'}
                </button>
              )}
            </div>

            <div className="cockpit-actions-row">
              <button
                type="button"
                className={`btn btn-sm ${activeDock === 'stories' ? 'btn-primary' : ''}`}
                onClick={() => toggleDock('stories')}
                title="Open User Stories effort and ROI ledger"
              >
                <History size={12} />
                <span>Stories</span>
                <span className="mono">{data?.stories.length ?? 0}</span>
              </button>
              <button
                type="button"
                className={`btn btn-sm ${activeDock === 'roles' ? 'btn-primary' : ''}`}
                onClick={() => toggleDock('roles')}
                title="Open Token & Cost Savings by Role table"
              >
                <Activity size={12} />
                <span>Roles</span>
              </button>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => void loadDashboard()}
                disabled={loading}
                title="Refresh dashboard metrics"
              >
                <RefreshCw size={12} className={loading ? 'spin' : ''} />
                <span>Refresh</span>
              </button>
            </div>
          </div>

          <div className="cockpit-annunciator-row2">
            <div className="cockpit-status-pills">
              <div className="dash-segmented" role="group" aria-label="Repository scope">
                <button
                  type="button"
                  className={`dash-seg-btn ${scope === 'repo' ? 'active' : ''}`}
                  onClick={() => setScope('repo')}
                >
                  Active repo
                </button>
                <button
                  type="button"
                  className={`dash-seg-btn ${scope === 'all' ? 'active' : ''}`}
                  onClick={() => setScope('all')}
                >
                  All repos
                </button>
              </div>

              <div className="dash-segmented" role="group" aria-label="Time window">
                {DAY_PRESETS.map((preset) => (
                  <button
                    key={preset.value}
                    type="button"
                    className={`dash-seg-btn ${days === preset.value ? 'active' : ''}`}
                    onClick={() => setDays(preset.value)}
                  >
                    {preset.label}
                  </button>
                ))}
              </div>

              <label className="dash-select-wrap" title="Frontier cloud model pricing baseline">
                <span className="dash-select-label">vs</span>
                <select
                  id="dash-benchmark-select"
                  className="dash-select"
                  value={benchmark}
                  onChange={(e) => setBenchmark(e.target.value)}
                >
                  {(
                    data?.available_benchmarks ?? [
                      {
                        id: 'claude-sonnet-4-6',
                        label: 'Claude Sonnet 4.6',
                        input_per_1m_usd: 3,
                        output_per_1m_usd: 15,
                      },
                      {
                        id: 'claude-opus-4-6',
                        label: 'Claude Opus 4.6',
                        input_per_1m_usd: 5,
                        output_per_1m_usd: 25,
                      },
                      {
                        id: 'gpt-5.2',
                        label: 'GPT-5.2 / Codex',
                        input_per_1m_usd: 1.75,
                        output_per_1m_usd: 14,
                      },
                      {
                        id: 'gemini-2.5-pro',
                        label: 'Gemini 2.5 Pro',
                        input_per_1m_usd: 1.25,
                        output_per_1m_usd: 10,
                      },
                    ]
                  ).map((b) => (
                    <option key={b.id} value={b.id}>
                      {b.label} (${b.input_per_1m_usd}/${b.output_per_1m_usd})
                    </option>
                  ))}
                </select>
              </label>

              <div
                className="dash-segmented"
                role="group"
                aria-label="Frontier efficiency assumption"
                title="Adjust how many tokens you expect a direct Frontier cloud model would need compared to VibeFab's hybrid pipeline"
              >
                {EFFICIENCY_PRESETS.map((preset) => (
                  <button
                    key={preset.value}
                    type="button"
                    className={`dash-seg-btn ${Math.abs(frontierEfficiency - preset.value) < 0.01 ? 'active' : ''}`}
                    title={preset.hint}
                    onClick={() => setFrontierEfficiency(preset.value)}
                  >
                    {preset.label}
                  </button>
                ))}
              </div>
            </div>

            {/* Compact Live Factory Queue Strip */}
            <div className="cockpit-dash-queue-inline">
              {(() => {
                const dashActiveRuns = Array.isArray(runtime.active_runs)
                  ? runtime.active_runs
                  : runtime.active_run
                    ? [runtime.active_run]
                    : []
                const dashMaxParallel = Math.max(1, runtime.max_parallel_issues ?? 1)
                const dashAtCapacity = dashActiveRuns.length >= dashMaxParallel
                const soleRun = dashActiveRuns.length === 1 ? dashActiveRuns[0] : null
                return (
                  <>
                    <button
                      type="button"
                      className={`badge badge-${dashActiveRuns.length > 0 || runtime.worker_state === 'running' ? 'cobalt' : runtime.daemon.running ? 'emerald' : 'slate'} dash-clickable-badge`}
                      onClick={onNavigateMonitor}
                      title={
                        dashActiveRuns.length > 1
                          ? `${dashActiveRuns.length}/${dashMaxParallel} issues running — click to open Live Monitor Summary`
                          : soleRun
                            ? `${buildIterationSummary(soleRun).sentence} — click to open Live Monitor`
                            : 'Open Live Monitor'
                      }
                    >
                      {dashActiveRuns.length > 1
                        ? `${dashActiveRuns.length}/${dashMaxParallel} running`
                        : soleRun
                          ? `Running #${soleRun.issue_number}`
                          : runtime.worker_state === 'running'
                            ? 'Running'
                            : runtime.daemon.running
                              ? 'Auto-run'
                              : 'Idle'}
                    </button>
                    <button
                      type="button"
                      className="cockpit-kpi-pill"
                      onClick={onNavigateBoard}
                      title="Ready eligible issues"
                    >
                      <span>Ready</span>
                      <strong className="mono">{board.counts.ready_eligible}</strong>
                    </button>
                    <button
                      type="button"
                      className={`cockpit-kpi-pill ${board.counts.changes_requested > 0 ? 'tone-amber' : ''}`}
                      onClick={onNavigateBoard}
                      title="Changes requested / rework"
                    >
                      <span>Rework</span>
                      <strong className="mono">{board.counts.changes_requested}</strong>
                    </button>
                    <button
                      type="button"
                      className={`cockpit-kpi-pill ${board.counts.ready_for_merge > 0 ? 'tone-teal' : ''}`}
                      onClick={onNavigateBoard}
                      title="Ready for merge"
                    >
                      <span>Merge</span>
                      <strong className="mono">{board.counts.ready_for_merge}</strong>
                    </button>
                    <button
                      type="button"
                      className={`cockpit-kpi-pill ${board.counts.needs_human > 0 ? 'tone-crimson' : ''}`}
                      onClick={onNavigateBoard}
                      title="Needs human attention"
                    >
                      <span>Human</span>
                      <strong className="mono">{board.counts.needs_human}</strong>
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={onNavigateBoard}
                      title="Open Issue Board"
                    >
                      <KanbanSquare size={12} />
                      <span>Board</span>
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm btn-primary"
                      onClick={onRunNext}
                      disabled={
                        busyAction ||
                        dashAtCapacity ||
                        board.totals.eligible_count === 0
                      }
                      title={
                        dashAtCapacity
                          ? `At concurrency cap (${dashActiveRuns.length}/${dashMaxParallel})`
                          : 'Run the next eligible issue'
                      }
                    >
                      <Sparkles size={12} />
                      <span>Run next</span>
                    </button>
                  </>
                )
              })()}
            </div>
          </div>
        </header>

        {error && (
          <div className="alert-banner error cockpit-inline-alert" role="alert">
            <span>{error}</span>
            <button type="button" className="btn btn-sm" onClick={() => void loadDashboard()}>
              Retry
            </button>
          </div>
        )}

        {/* Slim Verdict Signal Strip */}
        {verdict && (
          <div
            className={`cockpit-dash-verdict-strip tone-${verdict.tone}`}
            aria-label="Factory effectiveness verdict"
          >
            <div className="cockpit-dash-verdict-copy" title={verdict.detail}>
              <strong className="cockpit-dash-verdict-headline">{verdict.headline}</strong>
              <span className="cockpit-dash-verdict-detail">{verdict.detail}</span>
            </div>
            {verdict.signals.length > 0 && (
              <div className="cockpit-dash-verdict-signals">
                {verdict.signals.map((sig) => (
                  <span key={sig.label} className={`dash-signal-pill tone-${sig.tone}`}>
                    <span className="dash-signal-label">{sig.label}:</span>{' '}
                    <strong className="mono">{sig.value}</strong>
                  </span>
                ))}
              </div>
            )}
          </div>
        )}

        {/* Band 2: Core KPI Strip */}
        {eff &&
          cost &&
          tok &&
          (() => {
            const settledCount =
              eff.delivered_stories +
              eff.awaiting_merge_stories +
              eff.needs_human_stories +
              eff.blocked_stories
            const onlyInProgress = settledCount === 0 && eff.in_progress_stories > 0
            const settledActual = cost.settled_actual_cost_usd ?? cost.actual_total_cost_usd
            const inProgressActual = cost.in_progress_frontier_equiv_cost_usd ?? 0
            const stalledCost = cost.stalled_cost_usd ?? cost.wasted_cost_usd
            const stalledTokensPct = cost.stalled_tokens_pct ?? cost.wasted_tokens_pct
            const reworkCost = cost.rework_cost_usd ?? 0
            const reworkTokensPct = cost.rework_tokens_pct ?? 0
            return (
              <section
                className="cockpit-dash-kpis"
                aria-label="Core effectiveness and cost KPIs"
              >
                {/* Card 1: Est. API Value Saved (CLI Plan) or Net Cloud Savings (API) */}
                <div className="dash-kpi-card cockpit-dash-kpi">
                  <div className="dash-kpi-head">
                    <span className="dash-kpi-label">
                      {isCliPlan ? 'Est. API Value Saved' : 'Net Cloud Savings'}
                    </span>
                    <DollarSign size={14} className="dash-kpi-icon" />
                  </div>
                  {isCliPlan ? (
                    <>
                      <div className="dash-kpi-value-row">
                        <span
                          className={`dash-kpi-value mono ${
                            onlyInProgress
                              ? ''
                              : cost.net_savings_usd > 0
                                ? 'dash-text-emerald'
                                : cost.net_savings_usd < 0
                                  ? 'dash-text-crimson'
                                  : ''
                          }`}
                        >
                          {onlyInProgress ? 'Pending' : fmtSignedMoney(cost.net_savings_usd)}
                        </span>
                        {!onlyInProgress && cost.frontier_adjusted_cost_usd > 0 && (
                          <span
                            className={`badge badge-${cost.net_savings_usd >= 0 ? 'emerald' : 'crimson'} mono`}
                          >
                            {cost.net_savings_usd >= 0 ? (
                              <ArrowDownRight size={11} />
                            ) : (
                              <ArrowUpRight size={11} />
                            )}
                            {cost.net_savings_pct >= 0
                              ? `${cost.net_savings_pct.toFixed(0)}%`
                              : `${Math.abs(cost.net_savings_pct).toFixed(0)}% over`}
                          </span>
                        )}
                        <span className="badge badge-slate mono">$0 billed</span>
                      </div>
                      <div className="dash-kpi-foot">
                        {onlyInProgress ? (
                          <>
                            CLI: <strong className="mono">{tok.frontier_calls} calls</strong> · API
                            eq.{' '}
                            <strong className="mono">
                              {fmtMoney(cost.frontier_token_parity_cost_usd)}
                            </strong>
                          </>
                        ) : (
                          <>
                            Settled CLI{' '}
                            <strong className="mono">{fmtMoney(settledActual)}</strong> vs{' '}
                            <strong className="mono">
                              {fmtMoney(cost.frontier_adjusted_cost_usd)}
                            </strong>{' '}
                            · {tok.frontier_calls} calls ({formatTokens(tok.frontier_uncached_tokens)})
                          </>
                        )}
                      </div>
                    </>
                  ) : (
                    <>
                      <div className="dash-kpi-value-row">
                        <span
                          className={`dash-kpi-value mono ${
                            onlyInProgress
                              ? ''
                              : cost.net_savings_usd > 0
                                ? 'dash-text-emerald'
                                : cost.net_savings_usd < 0
                                  ? 'dash-text-crimson'
                                  : ''
                          }`}
                        >
                          {onlyInProgress ? 'Pending' : fmtSignedMoney(cost.net_savings_usd)}
                        </span>
                        {!onlyInProgress && cost.frontier_adjusted_cost_usd > 0 && (
                          <span
                            className={`badge badge-${cost.net_savings_usd >= 0 ? 'emerald' : 'crimson'} mono`}
                          >
                            {cost.net_savings_usd >= 0 ? (
                              <ArrowDownRight size={11} />
                            ) : (
                              <ArrowUpRight size={11} />
                            )}
                            {cost.net_savings_pct >= 0
                              ? `${cost.net_savings_pct.toFixed(0)}% saved`
                              : `${Math.abs(cost.net_savings_pct).toFixed(0)}% over`}
                          </span>
                        )}
                      </div>
                      <div className="dash-kpi-foot">
                        Settled <strong className="mono">{fmtMoney(settledActual)}</strong> vs
                        Frontier ({efficiencyPct}%){' '}
                        <strong className="mono">{fmtMoney(cost.frontier_adjusted_cost_usd)}</strong>
                        {inProgressActual > 0 ? ` · ${fmtMoney(inProgressActual)} active` : ''}
                      </div>
                    </>
                  )}
                </div>

                {/* Card 2: User Story Effort — Attempts, Turns, Rounds */}
                <div className="dash-kpi-card cockpit-dash-kpi">
                  <div className="dash-kpi-head">
                    <span className="dash-kpi-label">Attempts &amp; Turns / Story</span>
                    <Repeat size={14} className="dash-kpi-icon" />
                  </div>
                  <div className="dash-kpi-value-row">
                    <span
                      className={`dash-kpi-value mono ${
                        eff.avg_attempts_per_story === 0
                          ? ''
                          : eff.avg_attempts_per_story <= 1.5
                            ? 'dash-text-emerald'
                            : eff.avg_attempts_per_story <= 2.5
                              ? 'dash-text-amber'
                              : 'dash-text-crimson'
                      }`}
                    >
                      {eff.total_stories > 0 ? eff.avg_attempts_per_story.toFixed(1) : '—'}
                    </span>
                    <span className="dash-kpi-unit">attempts</span>
                    {eff.total_stories > 0 && (
                      <span className="badge badge-slate mono">
                        med {eff.median_attempts_per_story.toFixed(1)} · max{' '}
                        {eff.max_attempts_per_story}
                      </span>
                    )}
                  </div>
                  <div className="dash-kpi-foot">
                    <strong className="mono">{eff.avg_turns_per_story.toFixed(1)}</strong> turns (
                    {eff.avg_local_turns_per_story.toFixed(1)}L/
                    {eff.avg_frontier_turns_per_story.toFixed(1)}F) ·{' '}
                    <strong className="mono">{eff.avg_rework_rounds_per_story.toFixed(1)}</strong> rw ·{' '}
                    <strong className="mono">
                      {fmtDurationSecs(eff.avg_duration_seconds_per_story)}
                    </strong>
                  </div>
                </div>

                {/* Card 3: Delivery Effectiveness vs. Stall Drag */}
                <div className="dash-kpi-card cockpit-dash-kpi">
                  <div className="dash-kpi-head">
                    <span className="dash-kpi-label">Delivery vs. Stall Rate</span>
                    <CheckCircle2 size={14} className="dash-kpi-icon" />
                  </div>
                  <div className="dash-kpi-value-row">
                    <span
                      className={`dash-kpi-value mono ${
                        eff.total_stories === 0
                          ? ''
                          : eff.story_delivery_rate_pct >= 75
                            ? 'dash-text-emerald'
                            : eff.story_delivery_rate_pct >= 50
                              ? 'dash-text-amber'
                              : 'dash-text-crimson'
                      }`}
                    >
                      {eff.total_stories > 0 ? `${eff.story_delivery_rate_pct.toFixed(0)}%` : '—'}
                    </span>
                    <span className="dash-kpi-unit">delivered</span>
                    {eff.needs_human_stories + eff.blocked_stories > 0 && (
                      <span className="badge badge-crimson mono">
                        {eff.needs_human_rate_pct.toFixed(0)}% stalled
                      </span>
                    )}
                  </div>
                  <div className="dash-kpi-foot">
                    1st-pass{' '}
                    <strong className="mono">{eff.first_pass_story_rate_pct.toFixed(0)}%</strong> ·{' '}
                    <strong className="mono">{eff.delivered_stories}</strong> merged ·{' '}
                    <strong className="mono">
                      {eff.awaiting_merge_stories + eff.in_progress_stories}
                    </strong>{' '}
                    active ·{' '}
                    <strong className="mono">
                      {eff.needs_human_stories + eff.blocked_stories}
                    </strong>{' '}
                    stalled
                  </div>
                </div>

                {/* Card 4: Local Offload & Rework */}
                <div className="dash-kpi-card cockpit-dash-kpi">
                  <div className="dash-kpi-head">
                    <span className="dash-kpi-label">Local Offload &amp; Rework</span>
                    <Cpu size={14} className="dash-kpi-icon" />
                  </div>
                  <div className="dash-kpi-value-row">
                    <span className="dash-kpi-value mono">{tok.local_share_pct.toFixed(0)}%</span>
                    <span className="dash-kpi-unit">local</span>
                    {stalledTokensPct > 0 ? (
                      <span
                        className={`badge badge-${stalledTokensPct >= 35 ? 'crimson' : stalledTokensPct >= 15 ? 'amber' : 'slate'} mono`}
                        title={`Unrecovered tokens in stalled (needs human / blocked) stories. Incremental rework/retries on active & delivered stories: ${reworkTokensPct.toFixed(0)}%`}
                      >
                        {stalledTokensPct.toFixed(0)}% stalled
                      </span>
                    ) : reworkTokensPct > 0 ? (
                      <span
                        className={`badge badge-${reworkTokensPct >= 35 ? 'amber' : 'slate'} mono`}
                        title="Incremental rework runs, block-resolver fixes, and failed build retries on active/delivered stories (excludes preserved branch work)"
                      >
                        {reworkTokensPct.toFixed(0)}% rework
                      </span>
                    ) : null}
                  </div>
                  <div
                    className="dash-split-bar"
                    title={`Local: ${formatTokens(tok.local_uncached_tokens)} · Frontier: ${formatTokens(tok.frontier_uncached_tokens)}`}
                  >
                    <div
                      className="dash-split-local"
                      style={{ width: `${Math.max(0, Math.min(100, tok.local_share_pct))}%` }}
                    />
                    <div
                      className="dash-split-frontier"
                      style={{ width: `${Math.max(0, Math.min(100, tok.frontier_share_pct))}%` }}
                    />
                  </div>
                  <div className="dash-kpi-foot">
                    Cache <strong className="mono">{tok.local_cache_hit_pct.toFixed(0)}%</strong> ·{' '}
                    {stalledCost > 0 ? (
                      <span
                        title={`Unrecovered spend on stalled stories (${fmtMoney(stalledCost)}). Incremental rework overhead: ${fmtMoney(reworkCost)}`}
                      >
                        Stalled <strong className="mono">{fmtMoney(stalledCost)}</strong>
                      </span>
                    ) : (
                      <span title="Incremental rework runs and failed build retries (excludes preserved implementation work)">
                        Rework <strong className="mono">{fmtMoney(reworkCost)}</strong>
                      </span>
                    )}
                    {eff.avg_tokens_per_second > 0
                      ? ` · ${formatTps(eff.avg_tokens_per_second)} tok/s`
                      : ''}
                  </div>
                </div>
              </section>
            )
          })()}

        {/* Band 3: 3-Bay Above-the-Fold Analytics Grid */}
        {data && eff && cost ? (
          (() => {
            const settledCount =
              eff.delivered_stories +
              eff.awaiting_merge_stories +
              eff.needs_human_stories +
              eff.blocked_stories
            const onlyInProgress = settledCount === 0 && eff.in_progress_stories > 0
            const settledActual = cost.settled_actual_cost_usd ?? cost.actual_total_cost_usd
            const inProgressActual = cost.in_progress_frontier_equiv_cost_usd ?? 0
            const stalledCost = cost.stalled_cost_usd ?? cost.wasted_cost_usd
            const reworkCost = cost.rework_cost_usd ?? 0
            return (
          <section className="cockpit-dash-analytics" aria-label="Analytics instrument bays">
            {/* Bay 1: Cumulative Spend Comparison */}
            <div className="cockpit-dash-bay">
              <div className="cockpit-dash-bay-head">
                <div className="dash-panel-title-wrap">
                  <DollarSign size={14} />
                  <h3>
                    {isCliPlan
                      ? 'Frontier CLI vs. Cloud API Equiv.'
                      : 'Actual Spend vs. Frontier Baseline'}
                  </h3>
                </div>
                <span className="mono dash-panel-meta">
                  {data.benchmark.label} · {efficiencyPct}%
                </span>
              </div>
              <div className="cockpit-dash-bay-body">
                <SpendComparisonChart
                  timeline={data.timeline}
                  actualTotal={onlyInProgress ? cost.actual_total_cost_usd : settledActual}
                  frontierAdjustedTotal={cost.frontier_adjusted_cost_usd}
                  frontierParityTotal={cost.frontier_token_parity_cost_usd}
                  benchmarkLabel={data.benchmark.label}
                  efficiencyPct={efficiencyPct}
                  isCliPlan={isCliPlan}
                />
                <div className="dash-cost-breakdown-strip">
                  <div>
                    <span className="dash-mini-label">
                      {isCliPlan ? 'Billed API' : 'Local spend'}
                    </span>
                    <strong className="mono">
                      {fmtMoney(
                        isCliPlan ? cost.actual_recorded_cost_usd : cost.actual_local_cost_usd,
                      )}
                    </strong>
                  </div>
                  <div
                    title={
                      inProgressActual > 0
                        ? `Settled: ${fmtMoney(settledActual)} · In-progress (excluded from Net Savings until settled): ${fmtMoney(inProgressActual)}`
                        : undefined
                    }
                  >
                    <span className="dash-mini-label">
                      {isCliPlan ? 'Settled CLI eq.' : 'Settled actual'}
                    </span>
                    <strong className="mono">
                      {fmtMoney(onlyInProgress ? cost.actual_frontier_cost_usd : settledActual)}
                    </strong>
                  </div>
                  <div
                    title={
                      stalledCost > 0
                        ? `Unrecovered spend on stalled stories · Incremental rework overhead: ${fmtMoney(reworkCost)}`
                        : 'Incremental rework runs & failed build retries (preserved work excluded)'
                    }
                  >
                    <span className="dash-mini-label">
                      {stalledCost > 0 ? 'Stalled' : 'Rework'}
                    </span>
                    <strong
                      className={`mono ${
                        stalledCost > 0
                          ? 'dash-text-crimson'
                          : reworkCost > 0
                            ? 'dash-text-amber'
                            : ''
                      }`}
                    >
                      {fmtMoney(stalledCost > 0 ? stalledCost : reworkCost)}
                    </strong>
                  </div>
                  <div>
                    <span className="dash-mini-label">100% Cloud eq.</span>
                    <strong className="mono">{fmtMoney(cost.frontier_token_parity_cost_usd)}</strong>
                  </div>
                </div>
              </div>
            </div>

            {/* Bay 2: Attempts to Complete a User Story */}
            <div className="cockpit-dash-bay">
              <div className="cockpit-dash-bay-head">
                <div className="dash-panel-title-wrap">
                  <Layers size={14} />
                  <h3>Attempts / User Story</h3>
                </div>
                <span className="mono dash-panel-meta">
                  {eff.total_stories} {eff.total_stories === 1 ? 'story' : 'stories'} ({eff.total_runs} runs)
                </span>
              </div>
              <div className="cockpit-dash-bay-body">
                {eff.total_stories === 0 ? (
                  <div className="dash-chart-empty">No User Story runs in this window yet.</div>
                ) : (
                  <>
                    <div className="dash-dist-list">
                      {eff.attempt_distribution.map((b) => {
                        const inFlight = Math.max(0, b.stories - b.delivered - b.stalled)
                        const totalPct = (b.stories / maxAttemptBucketStories) * 100
                        const delPct = b.stories > 0 ? (b.delivered / b.stories) * totalPct : 0
                        const actPct = b.stories > 0 ? (inFlight / b.stories) * totalPct : 0
                        const stallPct = b.stories > 0 ? (b.stalled / b.stories) * totalPct : 0
                        return (
                          <div key={b.bucket} className="dash-dist-row">
                            <span className="dash-dist-label mono">{b.bucket}</span>
                            <div className="dash-dist-bar-wrap">
                              {delPct > 0 && (
                                <div
                                  className="dash-dist-seg emerald"
                                  style={{ width: `${delPct}%` }}
                                  title={`${b.delivered} delivered`}
                                />
                              )}
                              {actPct > 0 && (
                                <div
                                  className="dash-dist-seg cobalt"
                                  style={{ width: `${actPct}%` }}
                                  title={`${inFlight} active / awaiting merge`}
                                />
                              )}
                              {stallPct > 0 && (
                                <div
                                  className="dash-dist-seg crimson"
                                  style={{ width: `${stallPct}%` }}
                                  title={`${b.stalled} stalled (needs human / blocked)`}
                                />
                              )}
                            </div>
                            <span className="dash-dist-count mono">
                              {b.stories}
                              {b.stalled > 0 && (
                                <span className="dash-text-crimson"> ({b.stalled}✗)</span>
                              )}
                            </span>
                          </div>
                        )
                      })}
                    </div>

                    <div className="dash-dist-legend">
                      <span>
                        <i className="dash-dot-swatch emerald" /> Delivered
                      </span>
                      <span>
                        <i className="dash-dot-swatch cobalt" /> Active
                      </span>
                      <span>
                        <i className="dash-dot-swatch crimson" /> Stalled
                      </span>
                    </div>

                    <div className="dash-effort-stats-row">
                      <div>
                        <span className="dash-mini-label">Med turns</span>
                        <strong className="mono">{eff.median_turns_per_story.toFixed(1)}</strong>
                      </div>
                      <div>
                        <span className="dash-mini-label">Max turns</span>
                        <strong className="mono">{eff.max_turns_per_story}</strong>
                      </div>
                      <div>
                        <span className="dash-mini-label">Sub-tasks</span>
                        <strong className="mono">{eff.avg_sub_tasks_per_story.toFixed(2)}</strong>
                      </div>
                      <div>
                        <span className="dash-mini-label">Med time</span>
                        <strong className="mono">
                          {fmtDurationSecs(eff.median_duration_seconds_per_story)}
                        </strong>
                      </div>
                    </div>
                  </>
                )}
              </div>
            </div>

            {/* Bay 3: Stage Friction */}
            <div className="cockpit-dash-bay cockpit-dash-bay-friction">
              <div className="cockpit-dash-bay-head">
                <div className="dash-panel-title-wrap">
                  <AlertTriangle size={14} />
                  <h3>Stage Friction</h3>
                </div>
                <span className="mono dash-panel-meta">Loop &amp; fail rate</span>
              </div>
              <div className="cockpit-dash-bay-body cockpit-dash-friction-body">
                {data.stage_friction.length === 0 ? (
                  <div className="dash-chart-empty">No stage events recorded yet.</div>
                ) : (
                  <div className="dash-friction-scroll">
                    <div className="dash-friction-list">
                      {data.stage_friction.map((st) => {
                        const tone =
                          st.fail_rate_pct >= 35
                            ? 'crimson'
                            : st.fail_rate_pct >= 15
                              ? 'amber'
                              : 'emerald'
                        return (
                          <div key={st.stage} className="dash-friction-row">
                            <div className="dash-friction-meta">
                              <span className="dash-friction-name">{st.label}</span>
                              <span
                                className={`badge badge-${
                                  st.tier_primary === 'frontier'
                                    ? 'cobalt'
                                    : st.tier_primary === 'mixed'
                                      ? 'teal'
                                      : st.tier_primary === 'deterministic'
                                        ? 'slate'
                                        : 'emerald'
                                }`}
                              >
                                {st.tier_primary}
                              </span>
                              <span className="mono dash-friction-calls">
                                {st.fail_calls}/{st.total_calls}
                              </span>
                            </div>
                            <div className="dash-friction-bar-row">
                              <div className="dash-bar-track compact">
                                <div
                                  className={`dash-bar-fill tone-${tone}`}
                                  style={{
                                    width: `${Math.max(st.fail_calls > 0 ? 4 : 0, Math.min(100, st.fail_rate_pct))}%`,
                                  }}
                                />
                              </div>
                              <span className={`mono dash-friction-pct dash-text-${tone}`}>
                                {st.fail_rate_pct.toFixed(0)}%
                              </span>
                            </div>
                          </div>
                        )
                      })}
                    </div>
                  </div>
                )}
              </div>
            </div>
          </section>
            )
          })()
        ) : (
          <div className="cockpit-audit-center-state">
            {loading ? 'Loading dashboard metrics…' : 'No dashboard telemetry available.'}
          </div>
        )}
      </div>

      {/* Right-Edge Resizable Dock for Verbose Ledgers & Tables */}
      <EdgeDock<DashDockTab>
        ariaLabel="Dashboard ledgers"
        storageKey="vf-dashboard-dock-width"
        defaultWidth={760}
        minWidth={380}
        maxWidth={1120}
        tabs={dockTabs}
        activeTab={activeDock}
        onActiveTabChange={setActiveDock}
      />
    </section>
  )
})
