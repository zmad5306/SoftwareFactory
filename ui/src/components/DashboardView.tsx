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
import { formatProvenanceBadge, formatRelativeTime, formatTokens, formatTps } from '../format'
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
  onNavigateHistory: () => void
  onRunNext: () => void
  busyAction: boolean
}

type StoryFilter = 'all' | 'delivered' | 'drag' | 'split' | 'negative_roi'
type StorySort = 'recent' | 'attempts' | 'turns' | 'savings' | 'worst_roi'

const EFFICIENCY_PRESETS = [
  { value: 0.65, label: '65% Realistic', hint: 'Assumes Frontier cloud solves delivered stories in 35% fewer tokens than local models, with $0 credit for stalled stories.' },
  { value: 0.4, label: '40% Strict', hint: 'Stress test: assumes Frontier cloud needs 60% fewer tokens than local models, with $0 credit for stalled stories.' },
  { value: 1.0, label: '100% Parity', hint: '1:1 token-volume comparison on delivered stories (still $0 credit for stalled/failed stories).' },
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
          s.fallback_unblocks > 0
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

  return (
    <div className="dash-root" id="dashboard-view">
      {/* Header & Modeling Controls */}
      <div className="dash-toolbar">
        <div className="dash-toolbar-title">
          <h2 className="dash-heading">Effectiveness &amp; Cloud Cost Savings</h2>
          <p className="dash-subheading">
            Measures actual VibeFab performance vs. Frontier cloud models — rolling sub-tasks,
            rework rounds, and LLM turns back up to each User Story.
          </p>
        </div>

        <div className="dash-controls">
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
            <span className="dash-select-label">Compare vs</span>
            <select
              id="dash-benchmark-select"
              className="dash-select"
              value={benchmark}
              onChange={(e) => setBenchmark(e.target.value)}
            >
              {(data?.available_benchmarks ?? [
                { id: 'claude-sonnet-4-6', label: 'Claude Sonnet 4.6', input_per_1m_usd: 3, output_per_1m_usd: 15 },
                { id: 'claude-opus-4-6', label: 'Claude Opus 4.6', input_per_1m_usd: 5, output_per_1m_usd: 25 },
                { id: 'gpt-5.2', label: 'GPT-5.2 / Codex', input_per_1m_usd: 1.75, output_per_1m_usd: 14 },
                { id: 'gemini-2.5-pro', label: 'Gemini 2.5 Pro', input_per_1m_usd: 1.25, output_per_1m_usd: 10 },
              ]).map((b) => (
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

          <button
            type="button"
            className="btn btn-sm"
            onClick={() => void loadDashboard()}
            disabled={loading}
            title="Refresh dashboard metrics"
          >
            <RefreshCw size={13} className={loading ? 'spin' : ''} />
            <span>Refresh</span>
          </button>
        </div>
      </div>

      {error && (
        <div className="alert-banner error" role="alert">
          <span>{error}</span>
          <button type="button" className="btn btn-sm" onClick={() => void loadDashboard()}>
            Retry
          </button>
        </div>
      )}

      {/* Honest Verdict Banner + Live Queue Strip */}
      {verdict && (
        <section className={`dash-verdict tone-${verdict.tone}`} aria-label="Factory effectiveness verdict">
          <div className="dash-verdict-main">
            <div className="dash-verdict-head">
              <span className={`badge badge-${verdict.tone}`}>
                {verdict.tone === 'emerald' ? (
                  <TrendingUp size={12} />
                ) : verdict.tone === 'crimson' ? (
                  <TrendingDown size={12} />
                ) : (
                  <AlertTriangle size={12} />
                )}
                {verdict.label}
              </span>
              {healthAlerts.length > 0 && (
                <button
                  type="button"
                  className={`badge badge-${overview.factory_health?.status === 'critical' ? 'crimson' : 'amber'} dash-clickable-badge`}
                  onClick={() =>
                    document
                      .getElementById('factory-health-panel')
                      ?.scrollIntoView({ behavior: 'smooth', block: 'start' })
                  }
                  title="Jump to systemic factory health alerts below"
                >
                  <ShieldAlert size={11} />
                  {healthAlerts.length} Factory Health {healthAlerts.length === 1 ? 'alert' : 'alerts'}
                </button>
              )}
              <span className="dash-verdict-scope mono">
                {scope === 'all' ? 'All repositories' : activeRepo} ·{' '}
                {days === 0 ? 'All time' : `Last ${days}d`}
              </span>
            </div>
            <div className="dash-verdict-headline">{verdict.headline}</div>
            <p className="dash-verdict-detail">{verdict.detail}</p>
            {verdict.signals.length > 0 && (
              <div className="dash-verdict-signals">
                {verdict.signals.map((sig) => (
                  <span key={sig.label} className={`dash-signal-pill tone-${sig.tone}`}>
                    <span className="dash-signal-label">{sig.label}:</span>{' '}
                    <strong className="mono">{sig.value}</strong>
                  </span>
                ))}
              </div>
            )}
          </div>

          <div className="dash-queue-card">
            <div className="dash-queue-head">
              <span className="dash-queue-title">Live Factory Queue</span>
              <button
                type="button"
                className={`badge badge-${runtime.worker_state === 'running' ? 'cobalt' : runtime.daemon.running ? 'emerald' : 'slate'} dash-clickable-badge`}
                onClick={onNavigateMonitor}
                title="Open Live monitor"
              >
                {runtime.worker_state === 'running'
                  ? 'Running'
                  : runtime.daemon.running
                    ? 'Auto-run on'
                    : 'Idle'}
              </button>
            </div>
            <div className="dash-queue-grid">
              <button type="button" className="dash-queue-cell" onClick={onNavigateBoard}>
                <span className="dash-queue-num mono">{board.counts.ready_eligible}</span>
                <span className="dash-queue-lbl">Ready</span>
              </button>
              <button type="button" className="dash-queue-cell" onClick={onNavigateBoard}>
                <span className="dash-queue-num mono">{board.counts.changes_requested}</span>
                <span className="dash-queue-lbl">Rework</span>
              </button>
              <button type="button" className="dash-queue-cell" onClick={onNavigateBoard}>
                <span className="dash-queue-num mono">{board.counts.ready_for_merge}</span>
                <span className="dash-queue-lbl">Merge</span>
              </button>
              <button type="button" className="dash-queue-cell" onClick={onNavigateBoard}>
                <span
                  className={`dash-queue-num mono ${board.counts.needs_human > 0 ? 'dash-text-crimson' : ''}`}
                >
                  {board.counts.needs_human}
                </span>
                <span className="dash-queue-lbl">Human</span>
              </button>
            </div>
            <div className="dash-queue-actions">
              <button type="button" className="btn btn-sm" onClick={onNavigateBoard}>
                <KanbanSquare size={13} />
                Open Board
              </button>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                onClick={onRunNext}
                disabled={busyAction || runtime.worker_state === 'running' || board.totals.eligible_count === 0}
              >
                <Sparkles size={13} />
                Run next
              </button>
            </div>
          </div>
        </section>
      )}

      {/* Factory Health & Bug Watch (systemic cross-run alerts) */}
      {overview.factory_health && healthAlerts.length > 0 && (
        <section className="panel" id="factory-health-panel" aria-label="Factory health and bug watch">
          <div className="panel-header">
            <div className="dash-panel-title-wrap">
              <ShieldAlert
                size={15}
                color={
                  overview.factory_health.status === 'critical'
                    ? 'var(--tone-crimson-fg)'
                    : 'var(--tone-amber-fg)'
                }
              />
              <h3>Factory health &amp; bug watch</h3>
              <span
                className={`badge badge-${
                  overview.factory_health.status === 'critical' ? 'crimson' : 'amber'
                }`}
              >
                {healthAlerts.length} {healthAlerts.length === 1 ? 'alert' : 'alerts'}
              </span>
            </div>
            <span className="mono dash-panel-meta">
              Last {overview.factory_health.analyzed_runs} runs
            </span>
          </div>
          <div className="panel-body" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            {healthAlerts.map((alert) => {
              const catLabel =
                alert.category === 'factory_bug'
                  ? 'Factory bug'
                  : alert.category === 'efficiency'
                    ? 'Efficiency'
                    : 'Infra'
              return (
                <div
                  key={alert.id}
                  className={`plain-status-brief tone-${
                    alert.severity === 'critical' ? 'crimson' : 'amber'
                  }`}
                  style={{ marginBottom: 0 }}
                >
                  <div className="plain-status-brief-head">
                    <span
                      className={`badge badge-${
                        alert.category === 'factory_bug' ? 'crimson' : 'amber'
                      }`}
                    >
                      {catLabel}
                    </span>
                    <strong>{alert.title}</strong>
                  </div>
                  <p className="plain-status-brief-detail">{alert.plain_english_summary}</p>
                  <p className="plain-status-brief-next">
                    <span>Suggested fix:</span> {alert.suggested_fix}
                  </p>
                  {(alert.affected_issues.length > 0 || alert.run_ids.length > 0) && (
                    <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 2 }}>
                      {alert.affected_issues.map((num) => (
                        <button
                          key={`fh-iss-${num}`}
                          type="button"
                          className="btn btn-sm"
                          onClick={() => onSelectIssue(num)}
                        >
                          <span className="mono">#{num}</span>
                        </button>
                      ))}
                      {alert.run_ids[0] && (
                        <button
                          type="button"
                          className="btn btn-sm btn-ghost"
                          onClick={() => onInspectRun(alert.run_ids[0])}
                        >
                          Inspect latest run
                        </button>
                      )}
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        </section>
      )}

      {/* Primary KPI Row */}
      {eff && cost && tok && (() => {
        const isCliPlan =
          cost.billing_mode === 'cli_plan' ||
          (cost.actual_recorded_cost_usd === 0 && cost.unpriced_frontier_events > 0)
        const settledCount =
          eff.delivered_stories +
          eff.awaiting_merge_stories +
          eff.needs_human_stories +
          eff.blocked_stories
        const onlyInProgress = settledCount === 0 && eff.in_progress_stories > 0
        return (
        <section className="dash-kpi-grid" aria-label="Core effectiveness and cost KPIs">
          {/* Card 1: Frontier Quota Saved (CLI Plan) or Net Cloud Savings (API) */}
          <div className="dash-kpi-card">
            <div className="dash-kpi-head">
              <span className="dash-kpi-label">
                {isCliPlan ? 'Frontier Quota Offloaded (CLI Plan)' : 'Net Cloud Savings vs. Frontier'}
              </span>
              <DollarSign size={15} className="dash-kpi-icon" />
            </div>
            {isCliPlan ? (
              <>
                <div className="dash-kpi-value-row">
                  <span
                    className={`dash-kpi-value mono ${
                      tok.local_share_pct >= 70
                        ? 'dash-text-emerald'
                        : tok.local_share_pct >= 45
                          ? 'dash-text-amber'
                          : ''
                    }`}
                  >
                    {tok.local_share_pct.toFixed(0)}%
                  </span>
                  <span className="dash-kpi-unit">offloaded locally</span>
                  <span className="badge badge-slate mono">$0 billed</span>
                </div>
                <div className="dash-kpi-meta">
                  <span>
                    Frontier CLI: <strong className="mono">{tok.frontier_calls} calls</strong> (
                    {formatTokens(tok.frontier_uncached_tokens)} tok)
                  </span>
                </div>
                <div className="dash-kpi-foot">
                  {onlyInProgress ? (
                    <>
                      API-equiv. value if 100% {data?.benchmark.label}:{' '}
                      <strong className="mono">{fmtMoney(cost.frontier_token_parity_cost_usd)}</strong>{' '}
                      (est. {fmtMoney(cost.actual_frontier_cost_usd)} Frontier equiv. in progress)
                      <span className="dash-kpi-note">
                        Personal CLI plan ($0.00 API spend). Net ROI settles once active User Stories complete.
                      </span>
                    </>
                  ) : (
                    <>
                      Est. API value saved:{' '}
                      <strong
                        className={`mono ${
                          cost.net_savings_usd >= 0 ? 'dash-text-emerald' : 'dash-text-crimson'
                        }`}
                      >
                        {fmtSignedMoney(cost.net_savings_usd)}
                      </strong>{' '}
                      ({fmtMoney(cost.settled_actual_cost_usd ?? cost.actual_total_cost_usd)} equiv. vs{' '}
                      <span className="mono">{fmtMoney(cost.frontier_adjusted_cost_usd)}</span> direct)
                      <span className="dash-kpi-note">
                        Personal CLI plan ($0.00 billed) — dollar figures are {data?.benchmark.label} API-equivalent benchmarks.
                      </span>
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
                      {cost.net_savings_usd >= 0 ? <ArrowDownRight size={11} /> : <ArrowUpRight size={11} />}
                      {cost.net_savings_pct >= 0
                        ? `${cost.net_savings_pct.toFixed(0)}% saved`
                        : `${Math.abs(cost.net_savings_pct).toFixed(0)}% over`}
                    </span>
                  )}
                </div>
                <div className="dash-kpi-meta">
                  <span>
                    Actual: <strong className="mono">{fmtMoney(cost.actual_total_cost_usd)}</strong>
                  </span>
                  <span>·</span>
                  <span>
                    Est. Frontier ({efficiencyPct}%):{' '}
                    <strong className="mono">{fmtMoney(cost.frontier_adjusted_cost_usd)}</strong>
                  </span>
                </div>
                <div className="dash-kpi-foot">
                  {cost.cost_per_delivered_story_usd !== null &&
                  cost.frontier_cost_per_delivered_story_usd !== null ? (
                    <>
                      Per delivered story:{' '}
                      <strong className="mono">{fmtMoney(cost.cost_per_delivered_story_usd)}</strong> vs{' '}
                      <span className="mono">{fmtMoney(cost.frontier_cost_per_delivered_story_usd)}</span>{' '}
                      Frontier
                    </>
                  ) : (
                    <>
                      Token-parity cloud value:{' '}
                      <span className="mono">{fmtMoney(cost.frontier_token_parity_cost_usd)}</span>
                    </>
                  )}
                </div>
              </>
            )}
          </div>

          {/* Card 2: User Story Effort — Attempts, Turns, Rounds */}
          <div className="dash-kpi-card">
            <div className="dash-kpi-head">
              <span className="dash-kpi-label">
                Attempts &amp; Turns / User Story
              </span>
              <Repeat size={15} className="dash-kpi-icon" />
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
              <span className="dash-kpi-unit">attempts / story</span>
              {eff.total_stories > 0 && (
                <span className="badge badge-slate mono">
                  med {eff.median_attempts_per_story.toFixed(1)} · max {eff.max_attempts_per_story}
                </span>
              )}
            </div>
            <div className="dash-kpi-meta">
              <span>
                <strong className="mono">{eff.avg_turns_per_story.toFixed(1)}</strong> LLM turns
                ({eff.avg_local_turns_per_story.toFixed(1)}L / {eff.avg_frontier_turns_per_story.toFixed(1)}F)
              </span>
            </div>
            <div className="dash-kpi-foot">
              <strong className="mono">{eff.avg_rework_rounds_per_story.toFixed(1)}</strong> rework
              rounds · <strong className="mono">{eff.avg_merge_rounds_per_story.toFixed(1)}</strong>{' '}
              merge rounds · avg{' '}
              <strong className="mono">{fmtDurationSecs(eff.avg_duration_seconds_per_story)}</strong>
              {eff.total_sub_tasks_rolled_up > 0 && (
                <span className="dash-kpi-note">
                  {eff.total_sub_tasks_rolled_up} sub-task
                  {eff.total_sub_tasks_rolled_up === 1 ? '' : 's'} rolled into{' '}
                  {eff.stories_split_count} split User{' '}
                  {eff.stories_split_count === 1 ? 'Story' : 'Stories'} (basis:{' '}
                  {eff.effort_basis === 'delivered' ? 'delivered stories' : 'all stories'}).
                </span>
              )}
            </div>
          </div>

          {/* Card 3: Delivery Effectiveness vs. Stall Drag */}
          <div className="dash-kpi-card">
            <div className="dash-kpi-head">
              <span className="dash-kpi-label">Story Delivery vs. Stall Rate</span>
              <CheckCircle2 size={15} className="dash-kpi-icon" />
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
            <div className="dash-kpi-meta">
              <span>
                1st-pass: <strong className="mono">{eff.first_pass_story_rate_pct.toFixed(0)}%</strong>
              </span>
              <span>·</span>
              <span>
                Merge 1st-pass:{' '}
                <strong className="mono">{eff.merge_first_pass_rate_pct.toFixed(0)}%</strong>
              </span>
            </div>
            <div className="dash-kpi-foot">
              <strong className="mono">{eff.delivered_stories}</strong> merged ·{' '}
              <strong className="mono">{eff.awaiting_merge_stories + eff.in_progress_stories}</strong>{' '}
              active · <strong className="mono">{eff.needs_human_stories}</strong> needs human ·{' '}
              <strong className="mono">{eff.blocked_stories}</strong> blocked
              <span className="dash-kpi-note">
                Frontier unblock rescue used on{' '}
                <strong className="mono">{eff.fallback_unblock_story_rate_pct.toFixed(0)}%</strong> of
                stories · Autonomous local:{' '}
                <strong className="mono">{eff.autonomous_local_story_rate_pct.toFixed(0)}%</strong>
              </span>
            </div>
          </div>

          {/* Card 4: Local Offload & Waste Tax */}
          <div className="dash-kpi-card">
            <div className="dash-kpi-head">
              <span className="dash-kpi-label">Local Offload &amp; Waste Tax</span>
              <Cpu size={15} className="dash-kpi-icon" />
            </div>
            <div className="dash-kpi-value-row">
              <span className="dash-kpi-value mono">{tok.local_share_pct.toFixed(0)}%</span>
              <span className="dash-kpi-unit">local tokens</span>
              {cost.wasted_tokens_pct > 0 && (
                <span
                  className={`badge badge-${cost.wasted_tokens_pct >= 35 ? 'crimson' : cost.wasted_tokens_pct >= 18 ? 'amber' : 'slate'} mono`}
                  title="Percentage of uncached tokens burned on stalled runs or rework cycles"
                >
                  {cost.wasted_tokens_pct.toFixed(0)}% waste
                </span>
              )}
            </div>
            <div className="dash-split-bar" title={`Local: ${formatTokens(tok.local_uncached_tokens)} · Frontier: ${formatTokens(tok.frontier_uncached_tokens)}`}>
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
              <strong className="mono">{formatTokens(tok.local_uncached_tokens)}</strong> local vs{' '}
              <strong className="mono">{formatTokens(tok.frontier_uncached_tokens)}</strong> frontier
              uncached
              <span className="dash-kpi-note">
                Wasted spend: <strong className="mono">{fmtMoney(cost.wasted_cost_usd)}</strong> (
                {cost.wasted_cost_pct.toFixed(0)}%) · Cache hit{' '}
                <strong className="mono">{tok.local_cache_hit_pct.toFixed(0)}%</strong>
                {eff.avg_tokens_per_second > 0 ? ` · ${formatTps(eff.avg_tokens_per_second)}` : ''}
              </span>
            </div>
          </div>
        </section>
        )
      })()}

      {/* Charts Row: Cumulative Cost Comparison & Story Attempts Distribution */}
      {data && eff && cost && (() => {
        const isCliPlan =
          cost.billing_mode === 'cli_plan' ||
          (cost.actual_recorded_cost_usd === 0 && cost.unpriced_frontier_events > 0)
        return (
        <section className="dash-two-col">
          <div className="panel">
            <div className="panel-header">
              <div className="dash-panel-title-wrap">
                <DollarSign size={15} />
                <h3>
                  {isCliPlan
                    ? 'Frontier CLI Usage vs. Cloud API Equivalent'
                    : 'Actual Spend vs. Frontier Cloud Baseline'}
                </h3>
              </div>
              <span className="mono dash-panel-meta">
                {data.benchmark.label} · {efficiencyPct}% efficiency
              </span>
            </div>
            <div className="panel-body">
              <SpendComparisonChart
                timeline={data.timeline}
                actualTotal={cost.actual_total_cost_usd}
                frontierAdjustedTotal={cost.frontier_adjusted_cost_usd}
                frontierParityTotal={cost.frontier_token_parity_cost_usd}
                benchmarkLabel={data.benchmark.label}
                efficiencyPct={efficiencyPct}
                isCliPlan={isCliPlan}
              />
              <div className="dash-cost-breakdown-strip">
                <div>
                  <span className="dash-mini-label">
                    {isCliPlan ? 'Billed API spend' : 'Local API spend'}
                  </span>
                  <strong className="mono">
                    {fmtMoney(isCliPlan ? cost.actual_recorded_cost_usd : cost.actual_local_cost_usd)}
                  </strong>
                </div>
                <div>
                  <span className="dash-mini-label">
                    {isCliPlan ? 'Frontier CLI (API-equiv.)' : 'Frontier spend'}
                  </span>
                  <strong className="mono">{fmtMoney(cost.actual_frontier_cost_usd)}</strong>
                </div>
                <div>
                  <span className="dash-mini-label">
                    {isCliPlan ? 'Rework / stall equiv.' : 'Stalled / rework waste'}
                  </span>
                  <strong className={`mono ${cost.wasted_cost_usd > 0 ? 'dash-text-amber' : ''}`}>
                    {fmtMoney(cost.wasted_cost_usd)}
                  </strong>
                </div>
                <div>
                  <span className="dash-mini-label">100% Frontier API value</span>
                  <strong className="mono">{fmtMoney(cost.frontier_token_parity_cost_usd)}</strong>
                </div>
              </div>
            </div>
          </div>

          <div className="panel">
            <div className="panel-header">
              <div className="dash-panel-title-wrap">
                <Layers size={15} />
                <h3>Attempts to Complete a User Story</h3>
              </div>
              <span className="mono dash-panel-meta">
                {eff.total_stories} User {eff.total_stories === 1 ? 'Story' : 'Stories'} ({eff.total_runs} runs)
              </span>
            </div>
            <div className="panel-body">
              {eff.total_stories === 0 ? (
                <div className="dash-chart-empty">
                  No User Story runs in this window yet.
                </div>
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
                              <span className="dash-text-crimson"> ({b.stalled} stalled)</span>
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
                      <i className="dash-dot-swatch cobalt" /> Active / Awaiting merge
                    </span>
                    <span>
                      <i className="dash-dot-swatch crimson" /> Stalled (Needs human / Blocked)
                    </span>
                  </div>

                  <div className="dash-effort-stats-row">
                    <div>
                      <span className="dash-mini-label">Median turns / story</span>
                      <strong className="mono">{eff.median_turns_per_story.toFixed(1)}</strong>
                    </div>
                    <div>
                      <span className="dash-mini-label">Max turns / story</span>
                      <strong className="mono">{eff.max_turns_per_story}</strong>
                    </div>
                    <div>
                      <span className="dash-mini-label">Avg sub-tasks / story</span>
                      <strong className="mono">{eff.avg_sub_tasks_per_story.toFixed(2)}</strong>
                    </div>
                    <div>
                      <span className="dash-mini-label">Median duration</span>
                      <strong className="mono">{fmtDurationSecs(eff.median_duration_seconds_per_story)}</strong>
                    </div>
                  </div>
                </>
              )}
            </div>
          </div>
        </section>
        )
      })()}

      {/* Stage Friction & Role Economics */}
      {data && (
        <section className="dash-two-col">
          <div className="panel">
            <div className="panel-header">
              <div className="dash-panel-title-wrap">
                <AlertTriangle size={15} />
                <h3>Stage Friction — Where Stories Loop or Stall</h3>
              </div>
              <span className="mono dash-panel-meta">Rejection &amp; failure rate</span>
            </div>
            <div className="panel-body">
              {data.stage_friction.length === 0 ? (
                <div className="dash-chart-empty">No stage events recorded yet.</div>
              ) : (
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
                                  : 'emerald'
                            }`}
                          >
                            {st.tier_primary}
                          </span>
                          <span className="mono dash-friction-calls">
                            {st.fail_calls}/{st.total_calls} failed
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
              )}
            </div>
          </div>

          <div className="panel">
            <div className="panel-header">
              <div className="dash-panel-title-wrap">
                <Activity size={15} />
                <h3>Token &amp; Cost Savings by Role</h3>
              </div>
              <span className="mono dash-panel-meta">
                {data.tokens.local_calls} local · {data.tokens.frontier_calls} frontier calls
              </span>
            </div>
            <div className="panel-body dash-table-body">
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
          </div>
        </section>
      )}

      {/* User Stories Effectiveness & ROI Ledger (Sub-Tasks Rolled Up) */}
      {data && (
        <section className="panel" aria-label="User Stories effort and cost ledger">
          <div className="panel-header dash-ledger-header">
            <div className="dash-panel-title-wrap">
              <History size={15} />
              <h3>User Stories — Attempts, Turns, Rounds &amp; ROI</h3>
              <span className="badge badge-slate mono">{filteredStories.length}</span>
            </div>

            <div className="dash-ledger-controls">
              <div className="dash-filter-pills" role="group" aria-label="Filter User Stories">
                {(
                  [
                    ['all', 'All'],
                    ['delivered', 'Delivered'],
                    ['drag', 'Multi-attempt / Stalled'],
                    ['split', 'Split stories'],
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

              <button type="button" className="btn btn-sm" onClick={onNavigateHistory}>
                Full Run History
              </button>
            </div>
          </div>

          <div className="panel-body dash-table-body">
            {filteredStories.length === 0 ? (
              <div className="dash-chart-empty">
                {data.stories.length === 0
                  ? 'No User Story runs recorded in this window yet.'
                  : 'No User Stories match the current filter.'}
              </div>
            ) : (
              <div className="dash-table-scroll">
                <table className="dash-table dash-story-table">
                  <thead>
                    <tr>
                      <th>User Story</th>
                      <th>Outcome</th>
                      <th className="num">Attempts</th>
                      <th className="num">Rounds</th>
                      <th className="num">LLM Turns</th>
                      <th className="num">Wall Time</th>
                      <th className="num">Local %</th>
                      <th className="num">Actual / Frontier</th>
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
                                    title={expanded ? 'Hide rolled-up sub-tasks' : 'Show rolled-up sub-tasks'}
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
                                    <span className={`badge badge-${provMeta.tone}`} title={provMeta.description}>
                                      {provMeta.label}
                                    </span>
                                    {hasSubs && (
                                      <button
                                        type="button"
                                        className="badge badge-teal dash-clickable-badge mono"
                                        onClick={() => toggleExpandStory(rowKey)}
                                      >
                                        <GitBranch size={10} />
                                        {story.sub_task_count} sub-task
                                        {story.sub_task_count === 1 ? '' : 's'} rolled up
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
                              <tr key={`${rowKey}-sub-${sub.issue_number}`} className="dash-subtask-row">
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
                                  <span className="badge badge-slate mono">{sub.latest_status.replace(/^status:/, '')}</span>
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
        </section>
      )}

      {/* Multi-Repo Breakdown when viewing All Repos */}
      {data && scope === 'all' && data.repos.length > 1 && (
        <section className="panel" aria-label="Per-repository effectiveness breakdown">
          <div className="panel-header">
            <div className="dash-panel-title-wrap">
              <GitBranch size={15} />
              <h3>Effectiveness &amp; Savings by Repository</h3>
            </div>
            <span className="mono dash-panel-meta">{data.repos.length} repositories</span>
          </div>
          <div className="panel-body dash-table-body">
            <div className="dash-table-scroll">
              <table className="dash-table">
                <thead>
                  <tr>
                    <th>Repository</th>
                    <th className="num">User Stories</th>
                    <th className="num">Delivery %</th>
                    <th className="num">Avg Attempts</th>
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
          </div>
        </section>
      )}
    </div>
  )
})
