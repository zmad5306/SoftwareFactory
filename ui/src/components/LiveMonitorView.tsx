import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Cpu,
  Gauge,
  GitBranch,
  History,
  Loader2,
  RotateCcw,
  ShieldAlert,
  Sparkles,
  Terminal,
  Wrench,
  X,
  XCircle,
} from 'lucide-react'
import {
  type PointerEvent as ReactPointerEvent,
  memo,
  useEffect,
  useRef,
  useState,
} from 'react'
import {
  PIPELINE_STAGES,
  buildActiveRunBriefing,
  buildRunOutcomeBriefing,
  formatFrontierPurposeSummary,
  formatProvenanceBadge,
  formatRoleName,
  formatStageDecision,
  formatStatusLabel,
  formatTimeShort,
  formatTokens,
  formatTps,
  formatUsd,
  normalizeStageKey,
  resolvePipelineStageStates,
  statusTone,
  totalTokens,
  uncachedTokens,
} from '../format'
import type {
  ActiveStageRecord,
  BoardPayload,
  OverviewPayload,
  RunSummary,
  RuntimeState,
  SystemStatsSnapshot,
} from '../types'
import { IssueLifecycleModal } from './IssueLifecycleDiagram'
import { RouterBadge } from './RouterBadge'
import { ClusterArcDial, ServerTelemetryClusterPod } from './ServerStatsPanel'
import { ThroughputGauge } from './ThroughputGauge'
import { SandboxBackendBadge } from './UIVerificationPanel'

type MonitorDockTab = 'activity' | 'logs' | 'retries'

const DOCK_WIDTH_STORAGE_KEY = 'vf-monitor-dock-width'
const DEFAULT_DOCK_WIDTH = 520
const MIN_DOCK_WIDTH = 320
const MAX_DOCK_WIDTH = 1100

function clampDockWidth(width: number): number {
  const viewportMax =
    typeof window !== 'undefined'
      ? Math.max(MIN_DOCK_WIDTH, Math.min(MAX_DOCK_WIDTH, window.innerWidth - 56))
      : MAX_DOCK_WIDTH
  return Math.max(MIN_DOCK_WIDTH, Math.min(viewportMax, Math.round(width)))
}

function readStoredDockWidth(): number {
  if (typeof window === 'undefined') return DEFAULT_DOCK_WIDTH
  try {
    const raw = window.localStorage.getItem(DOCK_WIDTH_STORAGE_KEY)
    if (!raw) return DEFAULT_DOCK_WIDTH
    const parsed = Number.parseInt(raw, 10)
    return Number.isFinite(parsed) ? clampDockWidth(parsed) : DEFAULT_DOCK_WIDTH
  } catch {
    return DEFAULT_DOCK_WIDTH
  }
}

interface LiveMonitorViewProps {
  overview: OverviewPayload
  board: BoardPayload
  runtime: RuntimeState
  runs?: RunSummary[]
  systemStats: SystemStatsSnapshot | null
  connected: boolean
  refreshingSystemStats?: boolean
  onRefreshSystemStats?: () => void
  onInspectRun: (runId: string, eventId?: number | null) => void
  onSelectIssue?: (issueNumber: number) => void
}

function secondsSince(iso: string | undefined, nowMs: number): number {
  if (!iso) return 0
  const ts = Date.parse(iso)
  if (Number.isNaN(ts)) return 0
  return Math.max(0, Math.floor((nowMs - ts) / 1000))
}

function formatSecs(secs: number): string {
  if (secs < 60) return `${secs}s`
  const mins = Math.floor(secs / 60)
  const rem = secs % 60
  return `${mins}m ${rem}s`
}

function summarizeReworkEvent(rw: {
  summary?: string
  feedback: string
  rejecting_gate: string
}): string {
  const direct = (rw.summary || '').trim()
  if (direct) return direct
  const raw = (rw.feedback || '').trim()
  if (!raw) return `Rejected at ${formatRoleName(rw.rejecting_gate)}`
  const primary = raw.split('## Previous Unresolved Feedback')[0].trim() || raw
  const cmdMatch = primary.match(
    /Command\s+[`']([^`']+)[`'](?:\s+\[[^\]]+\])?(?:\s+\([^)]*\))?\s+failed(?:\s+with)?\s*\(?exit(?:\s+code)?\s+(-?\d+)\)?/i,
  )
  if (cmdMatch) {
    return `${cmdMatch[1]} failed (exit ${cmdMatch[2]})`
  }
  const cleaned = primary
    .replace(/^\[[^\]]+\]\s*/g, '')
    .replace(/\s+/g, ' ')
    .trim()
  if (cleaned.length <= 150) return cleaned
  const clipped = cleaned.slice(0, 149)
  const lastSpace = clipped.lastIndexOf(' ')
  return `${(lastSpace > 40 ? clipped.slice(0, lastSpace) : clipped).replace(/[\s,;:-]+$/, '')}…`
}

export const LiveMonitorView = memo(function LiveMonitorView({
  overview,
  board,
  runtime,
  runs = [],
  systemStats,
  connected,
  refreshingSystemStats = false,
  onRefreshSystemStats,
  onInspectRun,
  onSelectIssue,
}: LiveMonitorViewProps) {
  const [autoScroll, setAutoScroll] = useState(true)
  const [streamDrawerTab, setStreamDrawerTab] = useState<MonitorDockTab | null>(null)
  const [dockWidth, setDockWidth] = useState<number>(readStoredDockWidth)
  const [isResizingDock, setIsResizingDock] = useState(false)
  const [selectedStageKey, setSelectedStageKey] = useState<string | null>(null)
  const [briefingExpanded, setBriefingExpanded] = useState(false)
  const [historyOpenForIssue, setHistoryOpenForIssue] = useState<number | null>(null)
  const [expandedReworkIdx, setExpandedReworkIdx] = useState<Record<number, boolean>>({})
  const [reworkContextExpanded, setReworkContextExpanded] = useState(false)
  const [nowMs, setNowMs] = useState(() => Date.now())
  const logRef = useRef<HTMLDivElement | null>(null)
  const dockWidthRef = useRef(dockWidth)

  useEffect(() => {
    dockWidthRef.current = dockWidth
  }, [dockWidth])

  const persistDockWidth = (width: number) => {
    try {
      window.localStorage.setItem(DOCK_WIDTH_STORAGE_KEY, String(width))
    } catch {
      // Ignore storage errors in restricted browsing contexts.
    }
  }

  const handleDockResizeStart = (e: ReactPointerEvent<HTMLDivElement>) => {
    e.preventDefault()
    e.currentTarget.setPointerCapture(e.pointerId)
    setIsResizingDock(true)
  }

  const handleDockResizeMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!isResizingDock) return
    const next = clampDockWidth(window.innerWidth - e.clientX)
    dockWidthRef.current = next
    setDockWidth(next)
  }

  const handleDockResizeEnd = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!isResizingDock) return
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId)
    }
    setIsResizingDock(false)
    persistDockWidth(dockWidthRef.current)
  }

  const handleDockResizeReset = () => {
    const next = clampDockWidth(DEFAULT_DOCK_WIDTH)
    dockWidthRef.current = next
    setDockWidth(next)
    persistDockWidth(next)
  }

  const toggleDockTab = (tab: MonitorDockTab) => {
    setStreamDrawerTab((prev) => (prev === tab ? null : tab))
  }

  const activeRun = runtime.active_run
  const isBusy = runtime.worker_state === 'running'
  const monitoredIssueNumber = activeRun?.issue_number ?? runtime.last_run?.issue_number ?? null
  const showIssueHistory =
    monitoredIssueNumber != null && historyOpenForIssue === monitoredIssueNumber
  const toggleIssueHistory = () => {
    if (monitoredIssueNumber == null) return
    setHistoryOpenForIssue((prev) => (prev === monitoredIssueNumber ? null : monitoredIssueNumber))
  }
  const priorRunsForMonitored = monitoredIssueNumber
    ? runs.filter(
        (r) => r.issue_number === monitoredIssueNumber && r.run_id !== activeRun?.run_id,
      )
    : []
  const hasPriorHistory =
    priorRunsForMonitored.length > 0 || Boolean(activeRun?.is_rework)

  // Live 1-second ticker while a run is active so timers & heartbeat update continuously.
  useEffect(() => {
    if (!activeRun && !isBusy) return
    const id = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(id)
  }, [activeRun, isBusy])

  useEffect(() => {
    if (!isResizingDock) return
    const prevUserSelect = document.body.style.userSelect
    const prevCursor = document.body.style.cursor
    document.body.style.userSelect = 'none'
    document.body.style.cursor = 'col-resize'
    return () => {
      document.body.style.userSelect = prevUserSelect
      document.body.style.cursor = prevCursor
    }
  }, [isResizingDock])

  useEffect(() => {
    const onResize = () => setDockWidth((w) => clampDockWidth(w))
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  useEffect(() => {
    if (streamDrawerTab === 'logs' && autoScroll && logRef.current) {
      logRef.current.scrollTop = logRef.current.scrollHeight
    }
  }, [runtime.recent_logs.length, autoScroll, streamDrawerTab])

  useEffect(() => {
    if (!streamDrawerTab && !selectedStageKey && !briefingExpanded) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      if (selectedStageKey) {
        e.stopPropagation()
        setSelectedStageKey(null)
      } else if (briefingExpanded) {
        e.stopPropagation()
        setBriefingExpanded(false)
      } else if (streamDrawerTab) {
        e.stopPropagation()
        setStreamDrawerTab(null)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [streamDrawerTab, selectedStageKey, briefingExpanded])

  const activeUsage = activeRun ? activeRun.usage : runtime.last_run?.usage
  const activeTokens = uncachedTokens(activeUsage)
  const activeTotalTokens = totalTokens(activeUsage)
  const activeCachedTokens = activeUsage?.cached_tokens ?? 0
  const maxTokens = activeRun?.max_tokens ?? overview.guardrails.max_tokens_per_issue
  const tokenPct = Math.min(100, Math.round((activeTokens / Math.max(1, maxTokens)) * 100))

  const activeCost = activeRun
    ? activeRun.usage?.estimated_cost_usd ?? 0
    : runtime.last_run?.usage.estimated_cost_usd ?? 0
  const maxCost = activeRun?.max_cost_usd ?? overview.guardrails.max_cost_usd_per_issue
  const costPct = Math.min(100, Math.round((activeCost / Math.max(0.0001, maxCost)) * 100))

  const activeRework = activeRun ? activeRun.rework_cycles : runtime.last_run?.rework_cycles ?? 0
  const maxRework = activeRun?.max_rework_cycles ?? overview.guardrails.max_rework_cycles
  const activeStagnant = activeRun?.stagnant_cycles ?? 0
  const maxStagnant =
    activeRun?.max_stagnant_cycles ?? overview.guardrails.max_stagnant_cycles ?? 3
  const reworkPct =
    maxRework > 0
      ? Math.min(100, Math.round((activeRework / maxRework) * 100))
      : maxStagnant > 0
        ? Math.min(100, Math.round((activeStagnant / maxStagnant) * 100))
        : 0

  const stageStates = resolvePipelineStageStates(activeRun, runtime.last_run)
  const isFallbackActive = activeRun?.current_stage === 'fallback_unblock'
  const isAdversarialSecActive = activeRun?.current_stage === 'adversarial_security'
  const liveProvenance = activeRun ? activeRun.provenance : runtime.last_run?.provenance

  // Heartbeat & forward-progress timers
  const totalRunSecs = activeRun ? secondsSince(activeRun.started_at, nowMs) : 0
  const maxWallSecs =
    activeRun?.max_wall_time_seconds ?? overview.guardrails.max_wall_time_seconds ?? 2700
  const timePct =
    maxWallSecs > 0 ? Math.min(100, Math.round((totalRunSecs / maxWallSecs) * 100)) : 0
  const stageSecs = activeRun
    ? secondsSince(activeRun.stage_started_at || activeRun.started_at, nowMs)
    : 0
  const actionSecs = activeRun
    ? secondsSince(activeRun.action_started_at || activeRun.started_at, nowMs)
    : 0
  const idleSecs = activeRun
    ? secondsSince(activeRun.last_activity_at || activeRun.started_at, nowMs)
    : 0

  const heartbeatTone = idleSecs >= 180 ? 'crimson' : idleSecs >= 75 ? 'amber' : 'emerald'
  const heartbeatLabel =
    idleSecs >= 180
      ? `No response for ${formatSecs(idleSecs)}`
      : idleSecs >= 75
        ? `Long step · ${formatSecs(idleSecs)}`
        : `Active · ${formatSecs(idleSecs)} ago`

  const stepNum = activeRun?.current_step ?? 0
  const maxSteps = activeRun?.max_steps ?? 0
  const stepPct = maxSteps > 0 ? Math.min(100, Math.round((stepNum / maxSteps) * 100)) : 0
  const recentActivities = [...(activeRun?.activities || [])].reverse()
  const devCommands = activeRun?.dev_commands || []
  const qaCommands = activeRun?.qa_commands || []
  const integrityGuard = activeRun?.integrity_guard || null
  const routing = activeRun?.review_routing || null

  const reworkEvents = activeRun?.rework_events ?? []
  const hasReworkContext = Boolean(activeRun?.is_rework && activeRun?.rework_reason_summary)
  const retryCount = reworkEvents.length + (hasReworkContext ? 1 : 0)
  const devRetryCount = reworkEvents.filter((rw) => rw.is_dev_retry).length
  const gateReworkCount = reworkEvents.length - devRetryCount
  const retryChipLabel =
    gateReworkCount > 0 && devRetryCount > 0
      ? `${gateReworkCount} rework · ${devRetryCount} ${devRetryCount === 1 ? 'retry' : 'retries'}`
      : gateReworkCount > 0
        ? `${gateReworkCount} ${gateReworkCount === 1 ? 'rework' : 'reworks'}`
        : devRetryCount > 0
          ? `${devRetryCount} ${devRetryCount === 1 ? 'retry' : 'retries'}`
          : 'Rework context'

  const monitoredBoardIssue =
    monitoredIssueNumber != null && board
      ? board.issues.find((i) => i.number === monitoredIssueNumber) ?? null
      : null
  const monitoredParentStory =
    monitoredBoardIssue?.split_from != null && board
      ? board.issues.find((i) => i.number === monitoredBoardIssue.split_from) ?? null
      : null
  const monitoredTaskIndex =
    monitoredParentStory?.sub_issues && monitoredIssueNumber != null
      ? monitoredParentStory.sub_issues.findIndex((s) => s.number === monitoredIssueNumber) + 1
      : 0

  const activeStageKey = activeRun ? normalizeStageKey(activeRun.current_stage) : null
  const buildSteps = activeRun?.build_steps ?? []
  const activeBuildStep = buildSteps.find((bs) => bs.status === 'active') ?? null
  const completedBuildSteps = buildSteps.filter((bs) => bs.status === 'completed').length

  const stageRecordsByKey = new Map<string, ActiveStageRecord[]>()
  for (const rec of activeRun?.stages ?? []) {
    const key = normalizeStageKey(rec.stage || rec.role)
    const list = stageRecordsByKey.get(key)
    if (list) list.push(rec)
    else stageRecordsByKey.set(key, [rec])
  }

  const hasStagePopoverContent = (stageKey: string): boolean => {
    if ((stageRecordsByKey.get(stageKey)?.length ?? 0) > 0) return true
    if (activeStageKey === stageKey) return true
    if (stageKey === 'build' && (buildSteps.length >= 2 || devCommands.length > 0)) return true
    if (stageKey === 'test' && (qaCommands.length > 0 || Boolean(integrityGuard))) return true
    if (stageKey === 'review' && Boolean(routing && routing.reviewers.length > 0)) return true
    return false
  }

  const selectedStageRecords = selectedStageKey
    ? stageRecordsByKey.get(selectedStageKey) ?? []
    : []
  const selectedStageMeta = selectedStageKey
    ? PIPELINE_STAGES.find((s) => s.key === selectedStageKey) ?? null
    : null
  const isStageOverlayOpen = Boolean(
    selectedStageMeta && selectedStageKey && hasStagePopoverContent(selectedStageKey),
  )

  const hasProvenance = Boolean(
    liveProvenance &&
      (liveProvenance.local_calls > 0 ||
        liveProvenance.frontier_calls > 0 ||
        liveProvenance.local_uncached_tokens > 0 ||
        liveProvenance.frontier_uncached_tokens > 0 ||
        liveProvenance.used_fallback_unblock ||
        liveProvenance.used_adversarial_security),
  )

  const budgetTone = (pct: number): 'cobalt' | 'amber' | 'crimson' =>
    pct > 85 ? 'crimson' : pct > 65 ? 'amber' : 'cobalt'
  const reworkTone: 'emerald' | 'amber' | 'crimson' =
    (maxRework > 0
      ? activeRework >= maxRework
      : maxStagnant > 0 && activeStagnant >= maxStagnant)
      ? 'crimson'
      : (maxRework > 0 ? activeRework > 0 : activeStagnant > 0)
        ? 'amber'
        : 'emerald'

  return (
    <section
      aria-label="Live monitor"
      className={`cockpit-shell ${isResizingDock ? 'is-resizing-dock' : ''}`}
    >
      {/* Unified Glass-Cockpit Instrument Cluster */}
      <div className="cockpit-cluster">
        {/* Band 1: Flight Mode Annunciator Bar (Row 1: Identity & Actions | Row 2: Context & Runtime Metadata) */}
        <div className="cockpit-annunciator-bar">
          {(() => {
            const lastRunTone = runtime.last_run ? statusTone(runtime.last_run.final_status) : null
            const hasActiveMeta = Boolean(
              activeRun &&
                (activeRun.router_decisions ||
                  activeRun.profile ||
                  activeRun.sandbox_backend ||
                  isFallbackActive ||
                  isAdversarialSecActive),
            )
            const hasLastRunMeta = Boolean(
              !activeRun &&
                runtime.last_run &&
                (runtime.last_run.router_decisions ||
                  runtime.last_run.sandbox_backend ||
                  runtime.last_run.provenance),
            )
            const showSubRow = Boolean(monitoredParentStory || hasActiveMeta || hasLastRunMeta)

            return (
              <>
                <div className="cockpit-header-primary">
                  <div className="cockpit-header-id">
                    {isBusy ? (
                      <Loader2
                        size={15}
                        className="spin"
                        color={isFallbackActive ? 'var(--tone-amber-fg)' : 'var(--tone-cobalt-fg)'}
                        style={{ flexShrink: 0 }}
                      />
                    ) : runtime.last_run ? (
                      lastRunTone === 'crimson' ? (
                        <XCircle
                          size={15}
                          color="var(--tone-crimson-fg)"
                          style={{ flexShrink: 0 }}
                        />
                      ) : lastRunTone === 'amber' ? (
                        <AlertTriangle
                          size={15}
                          color="var(--tone-amber-fg)"
                          style={{ flexShrink: 0 }}
                        />
                      ) : (
                        <CheckCircle2
                          size={15}
                          color="var(--tone-emerald-fg)"
                          style={{ flexShrink: 0 }}
                        />
                      )
                    ) : (
                      <CheckCircle2
                        size={15}
                        color="var(--text-muted)"
                        style={{ flexShrink: 0 }}
                      />
                    )}

                    {!activeRun && runtime.last_run && (
                      <span className="cockpit-mode-tag">LAST RUN</span>
                    )}

                    {monitoredIssueNumber != null && (
                      onSelectIssue ? (
                        <button
                          type="button"
                          className="cockpit-issue-tag mono"
                          onClick={() => onSelectIssue(monitoredIssueNumber)}
                          title={`Open issue #${monitoredIssueNumber}`}
                        >
                          #{monitoredIssueNumber}
                        </button>
                      ) : (
                        <span className="cockpit-issue-tag mono">#{monitoredIssueNumber}</span>
                      )
                    )}

                    <h1
                      className="monitor-run-title"
                      title={
                        activeRun
                          ? `#${activeRun.issue_number}: ${activeRun.issue_title}`
                          : runtime.last_run
                            ? `#${runtime.last_run.issue_number}: ${runtime.last_run.issue_title}`
                            : 'Standby — no active run'
                      }
                    >
                      {activeRun
                        ? activeRun.issue_title
                        : runtime.last_run
                          ? runtime.last_run.issue_title
                          : 'Standby — no active run'}
                    </h1>

                    {activeRun ? (
                      <>
                        <span
                          className={`badge badge-${heartbeatTone} mono`}
                          id="live-heartbeat-badge"
                          title="Time since last model response, tool call, or stage event"
                        >
                          <Activity size={11} />
                          {heartbeatLabel}
                        </span>
                        <span className="cockpit-clock mono" title="Elapsed run wall time">
                          {formatSecs(totalRunSecs)}
                        </span>
                      </>
                    ) : runtime.last_run ? (
                      <span
                        className={`badge badge-${statusTone(runtime.last_run.final_status)}`}
                      >
                        {formatStatusLabel(runtime.last_run.final_status)}
                      </span>
                    ) : null}
                  </div>

                  {(activeRun || runtime.last_run) && (
                    <div className="cockpit-header-actions">
                      {activeRun
                        ? hasPriorHistory &&
                          monitoredIssueNumber != null && (
                            <button
                              id="btn-live-issue-history"
                              type="button"
                              className={`btn btn-sm ${showIssueHistory ? 'btn-primary' : ''}`}
                              onClick={toggleIssueHistory}
                              title={`Show complete multi-run lifecycle for issue #${monitoredIssueNumber}`}
                            >
                              <History size={13} />
                              <span>
                                History
                                {priorRunsForMonitored.length > 0
                                  ? ` (${priorRunsForMonitored.length + 1})`
                                  : ''}
                              </span>
                            </button>
                          )
                        : runtime.last_run && (
                            <>
                              {monitoredIssueNumber != null && (
                                <button
                                  id="btn-live-issue-history"
                                  type="button"
                                  className={`btn btn-sm ${showIssueHistory ? 'btn-primary' : ''}`}
                                  onClick={toggleIssueHistory}
                                  title={`Show complete lifecycle for issue #${monitoredIssueNumber}`}
                                >
                                  <History size={13} />
                                  <span>History</span>
                                </button>
                              )}
                              <button
                                type="button"
                                className="btn btn-sm"
                                onClick={() => onInspectRun(runtime.last_run!.run_id)}
                              >
                                View run
                              </button>
                            </>
                          )}
                    </div>
                  )}
                </div>

                {showSubRow && (
                  <div className="cockpit-header-sub">
                    {monitoredParentStory ? (
                      <div id="live-parent-story-ref" className="cockpit-parent-crumb">
                        <GitBranch
                          size={12}
                          color="var(--text-muted)"
                          style={{ flexShrink: 0 }}
                        />
                        <span className="cockpit-parent-label">Parent</span>
                        <button
                          type="button"
                          className="cockpit-parent-link"
                          onClick={() => onSelectIssue?.(monitoredParentStory.number)}
                          title={`Open parent story #${monitoredParentStory.number}: ${monitoredParentStory.title}`}
                        >
                          <span className="mono cockpit-parent-num">
                            #{monitoredParentStory.number}
                          </span>
                          <span className="cockpit-parent-title">
                            {monitoredParentStory.title}
                          </span>
                        </button>
                        {monitoredParentStory.sub_issue_progress &&
                          monitoredParentStory.sub_issue_progress.total > 0 && (
                            <span className="cockpit-parent-progress mono">
                              {monitoredTaskIndex > 0
                                ? `Task ${monitoredTaskIndex}/${monitoredParentStory.sub_issue_progress.total} · `
                                : ''}
                              {monitoredParentStory.sub_issue_progress.done}/
                              {monitoredParentStory.sub_issue_progress.total} done
                            </span>
                          )}
                      </div>
                    ) : (
                      <span />
                    )}

                    <div className="cockpit-header-meta">
                      {activeRun ? (
                        <>
                          <RouterBadge
                            id="live-router-badge"
                            decisions={activeRun.router_decisions}
                          />
                          <span className="badge badge-slate mono">{activeRun.profile}</span>
                          {activeRun.sandbox_backend && (
                            <SandboxBackendBadge
                              backend={activeRun.sandbox_backend}
                              services={activeRun.sandbox_services}
                            />
                          )}
                          {isFallbackActive && (
                            <span className="badge badge-amber" id="live-fallback-badge">
                              <Sparkles size={11} />
                              Frontier assist
                            </span>
                          )}
                          {isAdversarialSecActive && (
                            <span className="badge badge-ochre" id="live-adversarial-sec-badge">
                              <ShieldAlert size={11} />
                              Security audit
                            </span>
                          )}
                        </>
                      ) : runtime.last_run ? (
                        <>
                          <RouterBadge
                            id="last-run-router-badge"
                            decisions={runtime.last_run.router_decisions}
                          />
                          {runtime.last_run.sandbox_backend && (
                            <SandboxBackendBadge
                              backend={runtime.last_run.sandbox_backend}
                              services={runtime.last_run.sandbox_services}
                            />
                          )}
                          {runtime.last_run.provenance &&
                            (() => {
                              const b = formatProvenanceBadge(runtime.last_run.provenance.badge)
                              return (
                                <span className={`badge badge-${b.tone}`} title={b.description}>
                                  {runtime.last_run.provenance.used_fallback_unblock && (
                                    <Sparkles size={11} />
                                  )}
                                  {b.label}
                                </span>
                              )
                            })()}
                        </>
                      ) : null}
                    </div>
                  </div>
                )}
              </>
            )
          })()}
        </div>

        {/* Issue History modal */}
        {showIssueHistory && monitoredIssueNumber != null && (
          <IssueLifecycleModal
            issueNumber={monitoredIssueNumber}
            highlightedRunId={activeRun?.run_id ?? runtime.last_run?.run_id ?? null}
            refreshKey={`${activeRun?.run_id ?? runtime.last_run?.run_id ?? ''}:${activeRun?.current_stage ?? ''}:${activeRun?.stages.length ?? 0}:${activeRun?.rework_cycles ?? 0}`}
            onClose={() => setHistoryOpenForIssue(null)}
            onInspectRun={onInspectRun}
            onSelectIssue={onSelectIssue}
          />
        )}

        {/* Band 2: Interactive Phase Pipeline + Top-Level Step Progress + Pop-Down Overlay */}
        <div className="cockpit-waypoint-band">
          <div className="monitor-stepper-wrap">
            <div
              className="stage-stepper is-compact"
              style={{ ['--stage-count' as string]: PIPELINE_STAGES.length }}
            >
              {PIPELINE_STAGES.map((stage, idx) => {
                const resolved = stageStates[stage.key]
                const status = resolved?.status ?? 'pending'
                const lastDecision = resolved?.lastDecision
                const isBuildFallback = stage.key === 'build' && isFallbackActive
                const isStageActive = status === 'active' || isBuildFallback
                const stageRecords = stageRecordsByKey.get(stage.key) ?? []
                const hasDetails = hasStagePopoverContent(stage.key)
                const isSelected = selectedStageKey === stage.key && hasDetails
                const nodeClass = isBuildFallback
                  ? 'fallback'
                  : status === 'active'
                    ? 'active'
                    : status === 'failed'
                      ? 'rejected'
                      : status === 'done'
                        ? 'done'
                        : ''
                const nodeProgressPct = isStageActive
                  ? maxSteps > 0
                    ? Math.max(6, stepPct)
                    : buildSteps.length >= 2
                      ? Math.max(
                          6,
                          Math.round(
                            ((completedBuildSteps + (activeBuildStep ? 0.5 : 0)) /
                              buildSteps.length) *
                              100,
                          ),
                        )
                      : 0
                  : 0

                const content = (
                  <>
                    <div className="stage-node-top">
                      <span className="stage-node-index">
                        {String(idx + 1).padStart(2, '0')}
                      </span>
                      {hasDetails && (
                        <ChevronDown
                          size={11}
                          className={`stage-node-caret ${isSelected ? 'is-open' : ''}`}
                          aria-hidden="true"
                        />
                      )}
                    </div>
                    <span className="stage-node-name">
                      {isBuildFallback ? 'Assist' : stage.short}
                    </span>
                    <span className="stage-node-status">
                      {isBuildFallback
                        ? formatSecs(stageSecs)
                        : status === 'active'
                          ? maxSteps > 0
                            ? `step ${stepNum}/${maxSteps}`
                            : formatSecs(stageSecs)
                          : status === 'skipped'
                            ? 'skipped'
                            : status === 'stale'
                              ? 're-run'
                              : lastDecision
                                ? formatStageDecision(lastDecision)
                                : status === 'done'
                                  ? 'done'
                                  : 'pending'}
                    </span>
                    {nodeProgressPct > 0 && (
                      <span className="stage-node-progress" aria-hidden="true">
                        <span
                          className="stage-node-progress-fill"
                          style={{ width: `${nodeProgressPct}%` }}
                        />
                      </span>
                    )}
                  </>
                )

                if (hasDetails) {
                  return (
                    <button
                      key={stage.key}
                      type="button"
                      className={`stage-node is-interactive ${nodeClass} ${isSelected ? 'is-selected' : ''}`}
                      onClick={() => {
                        setBriefingExpanded(false)
                        setSelectedStageKey((prev) => (prev === stage.key ? null : stage.key))
                      }}
                      aria-expanded={isSelected}
                      title={
                        isStageActive
                          ? `${stage.label} — click to pop down live stage details`
                          : `${stage.label} — click to inspect ${stageRecords.length > 0 ? `${stageRecords.length} stage ${stageRecords.length === 1 ? 'record' : 'records'}` : 'stage details'}`
                      }
                    >
                      {content}
                    </button>
                  )
                }

                return (
                  <div
                    key={stage.key}
                    className={`stage-node ${nodeClass}`}
                    title={
                      isBuildFallback
                        ? 'Frontier assist — stepping in to finish the build'
                        : stage.label
                    }
                  >
                    {content}
                  </div>
                )
              })}
            </div>

            {/* Compact Top-Level Current Step Progress Strip */}
            {activeRun ? (
              (() => {
                const barPct =
                  maxSteps > 0
                    ? Math.max(4, stepPct)
                    : buildSteps.length >= 2
                      ? Math.max(
                          6,
                          Math.round(
                            ((completedBuildSteps + (activeBuildStep ? 0.5 : 0)) /
                              buildSteps.length) *
                              100,
                          ),
                        )
                      : 0
                const isActiveStageOpen = Boolean(
                  activeStageKey && selectedStageKey === activeStageKey,
                )
                return (
                  <div
                    className={`cockpit-progress-strip ${isFallbackActive ? 'is-fallback' : ''}`}
                    id="active-progress-card"
                  >
                    <div className="cockpit-progress-row">
                      <div className="cockpit-progress-left">
                        <span className="cockpit-exec-stage">
                          {isFallbackActive ? (
                            <Sparkles
                              size={13}
                              color="var(--tone-amber-fg)"
                              style={{ flexShrink: 0 }}
                            />
                          ) : activeRun.current_phase === 'tool_running' ? (
                            <Wrench
                              size={13}
                              color="var(--tone-cobalt-fg)"
                              style={{ flexShrink: 0 }}
                            />
                          ) : activeRun.current_phase === 'qa_command' ||
                            activeRun.current_phase === 'dev_command' ? (
                            <Terminal
                              size={13}
                              color="var(--tone-teal-fg)"
                              style={{ flexShrink: 0 }}
                            />
                          ) : activeRun.current_phase === 'json_repair' ||
                            activeRun.current_phase === 'dev_fixing' ? (
                            <AlertTriangle
                              size={13}
                              color="var(--tone-amber-fg)"
                              style={{ flexShrink: 0 }}
                            />
                          ) : (
                            <Cpu
                              size={13}
                              color="var(--tone-cobalt-fg)"
                              style={{ flexShrink: 0 }}
                            />
                          )}
                          <strong>{formatRoleName(activeRun.current_stage)}</strong>
                        </span>

                        {activeRun.active_tier && (
                          <span
                            className={`badge badge-${
                              activeRun.active_tier === 'frontier'
                                ? isFallbackActive
                                  ? 'amber'
                                  : 'cobalt'
                                : 'emerald'
                            }`}
                          >
                            {activeRun.active_tier === 'frontier' ? 'Frontier' : 'Local'}
                          </span>
                        )}

                        {activeRun.active_model && (
                          <span
                            className="mono cockpit-exec-model"
                            title={activeRun.active_model}
                          >
                            {activeRun.active_model}
                          </span>
                        )}

                        <span className="cockpit-exec-sep" aria-hidden="true" />

                        <span className="cockpit-progress-action mono">
                          <Loader2
                            size={12}
                            className="spin"
                            color={
                              isFallbackActive
                                ? 'var(--tone-amber-fg)'
                                : 'var(--tone-cobalt-fg)'
                            }
                            style={{ flexShrink: 0 }}
                          />
                          <span
                            className="cockpit-exec-action-text"
                            title={activeRun.current_action || 'Running stage...'}
                          >
                            {activeRun.current_action || 'Running stage...'}
                          </span>
                        </span>
                      </div>

                      <div className="cockpit-progress-right">
                        {buildSteps.length >= 2 && (
                          <button
                            type="button"
                            className="badge badge-cobalt mono cockpit-step-pill-btn"
                            onClick={() =>
                              setSelectedStageKey((prev) => (prev === 'build' ? null : 'build'))
                            }
                            title={
                              activeBuildStep
                                ? `Step ${activeBuildStep.index}/${activeBuildStep.total}: ${activeBuildStep.title} — click for build steps`
                                : `${completedBuildSteps}/${buildSteps.length} build steps completed — click to inspect`
                            }
                          >
                            Build{' '}
                            {activeBuildStep
                              ? `${activeBuildStep.index}/${activeBuildStep.total}`
                              : `${completedBuildSteps}/${buildSteps.length}`}
                          </button>
                        )}

                        <span className="mono cockpit-bay-sub">
                          {maxSteps > 0 ? `Step ${stepNum}/${maxSteps} (${stepPct}%) · ` : ''}
                          {formatSecs(actionSecs)} / {formatSecs(stageSecs)}
                        </span>

                        {retryCount > 0 && (
                          <button
                            type="button"
                            className={`cockpit-retry-chip ${streamDrawerTab === 'retries' ? 'is-active' : ''}`}
                            onClick={() => toggleDockTab('retries')}
                            aria-expanded={streamDrawerTab === 'retries'}
                            title="Inspect build retries & rework history in side panel"
                          >
                            <RotateCcw size={11} />
                            <span>{retryChipLabel}</span>
                          </button>
                        )}

                        {activeStageKey && (
                          <button
                            type="button"
                            className={`cockpit-pod-action ${isActiveStageOpen ? 'is-active' : ''}`}
                            onClick={() =>
                              setSelectedStageKey((prev) =>
                                prev === activeStageKey ? null : activeStageKey,
                              )
                            }
                            aria-expanded={isActiveStageOpen}
                            title="Pop down active stage details over gauges"
                          >
                            <span>{isActiveStageOpen ? 'Close' : 'Details'}</span>
                            {isActiveStageOpen ? (
                              <ChevronDown size={12} />
                            ) : (
                              <ChevronRight size={12} />
                            )}
                          </button>
                        )}
                      </div>
                    </div>

                    {barPct > 0 && (
                      <div className="cockpit-exec-progress-rail" aria-hidden="true">
                        <div
                          className="cockpit-exec-progress-fill"
                          style={{ width: `${barPct}%` }}
                        />
                      </div>
                    )}
                  </div>
                )
              })()
            ) : runtime.last_run ? (
              (() => {
                const outcome = buildRunOutcomeBriefing(runtime.last_run)
                const hasExtraDetail = Boolean(outcome.detail)
                return (
                  <div className="cockpit-progress-strip" id="last-run-plain-briefing" role="status">
                    <div className="cockpit-progress-row">
                      <div className="cockpit-progress-left">
                        <span className="cockpit-bay-kicker">Outcome</span>
                        <span className="cockpit-exec-sep" aria-hidden="true" />
                        <span
                          className={`cockpit-exec-headline tone-${outcome.tone}`}
                          title={outcome.headline}
                        >
                          {outcome.headline}
                        </span>
                        {outcome.nextStep && (
                          <span
                            className="cockpit-progress-next"
                            title={`Next: ${outcome.nextStep}`}
                          >
                            <strong>Next:</strong> {outcome.nextStep}
                          </span>
                        )}
                      </div>
                      <div className="cockpit-progress-right">
                        {hasExtraDetail && (
                          <button
                            type="button"
                            className={`cockpit-pod-action ${briefingExpanded ? 'is-active' : ''}`}
                            onClick={() => {
                              setSelectedStageKey(null)
                              setBriefingExpanded((v) => !v)
                            }}
                            aria-expanded={briefingExpanded}
                          >
                            <span>{briefingExpanded ? 'Close' : 'Details'}</span>
                            {briefingExpanded ? (
                              <ChevronDown size={12} />
                            ) : (
                              <ChevronRight size={12} />
                            )}
                          </button>
                        )}
                      </div>
                    </div>
                  </div>
                )
              })()
            ) : (
              <div className="cockpit-progress-strip">
                <div className="cockpit-progress-row">
                  <div className="cockpit-progress-left">
                    <span className="cockpit-bay-kicker">Standby</span>
                    <span className="cockpit-exec-sep" aria-hidden="true" />
                    <span className="cockpit-exec-standby-text">
                      All systems ready. Launch the next ready issue from{' '}
                      <strong>Run next</strong> in the top bar or pick an issue on the Board.
                    </span>
                  </div>
                </div>
              </div>
            )}
          </div>

          {/* Pop-Down Stage Details Overlay (floats over Band 3 gauges; close to reveal gauges) */}
          {isStageOverlayOpen &&
            selectedStageMeta &&
            selectedStageKey &&
            (() => {
              const isSelectedActive = Boolean(activeRun && selectedStageKey === activeStageKey)
              const briefing = isSelectedActive && activeRun ? buildActiveRunBriefing(activeRun) : null
              const showBuildSteps = selectedStageKey === 'build' && buildSteps.length >= 2
              const showDevChecks =
                devCommands.length > 0 && (selectedStageKey === 'build' || isSelectedActive)
              const showQaChecks =
                qaCommands.length > 0 && (selectedStageKey === 'test' || isSelectedActive)
              const showIntegrity =
                Boolean(integrityGuard) &&
                (selectedStageKey === 'build' ||
                  selectedStageKey === 'test' ||
                  isSelectedActive)
              const showReviewers =
                Boolean(routing && routing.reviewers.length > 0) &&
                (selectedStageKey === 'review' || isSelectedActive)
              const showGatesCol = showDevChecks || showQaChecks || showIntegrity || showReviewers

              return (
                <div
                  className="cockpit-stage-overlay"
                  role="region"
                  aria-label={`${selectedStageMeta.short} stage details`}
                >
                  <div className="cockpit-stage-overlay-head">
                    <div className="cockpit-stage-overlay-title">
                      <strong>{selectedStageMeta.label}</strong>
                      {isSelectedActive && (
                        <span className={`badge badge-${isFallbackActive ? 'amber' : 'cobalt'} mono`}>
                          Active · {formatSecs(stageSecs)}
                        </span>
                      )}
                      {selectedStageRecords.length > 0 && (
                        <span className="badge badge-slate mono">
                          {selectedStageRecords.length}{' '}
                          {selectedStageRecords.length === 1 ? 'entry' : 'entries'}
                        </span>
                      )}
                    </div>
                    <button
                      type="button"
                      className="cockpit-pod-action"
                      onClick={() => setSelectedStageKey(null)}
                      aria-label="Close stage details to view gauges"
                      title="Close overlay (Esc)"
                    >
                      <span>Close</span>
                      <X size={12} />
                    </button>
                  </div>

                  <div className="cockpit-stage-overlay-body">
                    {isSelectedActive && activeRun && briefing && (
                      <div className="cockpit-overlay-live-block">
                        <div className="cockpit-overlay-status-line" id="live-plain-briefing" role="status">
                          <span className={`cockpit-exec-headline tone-${briefing.tone}`}>
                            {briefing.headline}
                          </span>
                          {activeRun.active_model && (
                            <span className="mono cockpit-bay-sub">{activeRun.active_model}</span>
                          )}
                        </div>
                        <div className="cockpit-overlay-action mono">
                          <Loader2
                            size={12}
                            className="spin"
                            color={
                              isFallbackActive ? 'var(--tone-amber-fg)' : 'var(--tone-cobalt-fg)'
                            }
                            style={{ flexShrink: 0 }}
                          />
                          <span>{activeRun.current_action || 'Running stage...'}</span>
                        </div>
                        {briefing.whyLines.length > 0 && (
                          <ul className="cockpit-exec-why">
                            {briefing.whyLines.map((line, i) => (
                              <li key={i}>{line}</li>
                            ))}
                          </ul>
                        )}
                      </div>
                    )}

                    {(showBuildSteps || showGatesCol) && (
                      <div
                        className={`cockpit-exec-subgrid ${showBuildSteps && showGatesCol ? 'has-both' : ''}`}
                      >
                        {showBuildSteps && (
                          <div className="cockpit-exec-subcol">
                            <div className="cockpit-exec-subhead">
                              <span className="cockpit-bay-kicker">Build Steps</span>
                              <span className="mono cockpit-bay-sub">
                                {completedBuildSteps}/{buildSteps.length} done
                              </span>
                            </div>
                            <div
                              className="cockpit-step-list"
                              data-testid="live-build-steps-row"
                            >
                              {buildSteps.map((bs) => {
                                const indicator =
                                  bs.status === 'completed'
                                    ? '✓'
                                    : bs.status === 'active'
                                      ? '▶'
                                      : bs.status === 'failed'
                                        ? '✗'
                                        : '○'
                                return (
                                  <div
                                    key={`build-step-${bs.step_id}-${bs.index}`}
                                    className={`cockpit-step-item is-${bs.status}`}
                                    title={`${bs.step_id}: ${bs.title} (${bs.status})`}
                                  >
                                    <span className="cockpit-step-mark mono">{indicator}</span>
                                    <span className="cockpit-step-idx mono">
                                      {bs.index}/{bs.total}
                                    </span>
                                    <span className="cockpit-step-title">{bs.title}</span>
                                  </div>
                                )
                              })}
                            </div>
                          </div>
                        )}

                        {showGatesCol && (
                          <div className="cockpit-exec-subcol">
                            <div className="cockpit-exec-subhead">
                              <span className="cockpit-bay-kicker">Checks & Gates</span>
                            </div>
                            <div className="cockpit-gate-list">
                              {showDevChecks && (
                                <div className="cockpit-gate-row">
                                  <span className="cockpit-gate-label">
                                    {isFallbackActive ? 'Frontier' : 'Local'}
                                  </span>
                                  <div className="cockpit-gate-pills">
                                    {devCommands.map((cmd, idx) => {
                                      const warnCount = cmd.hygiene_warnings?.length ?? 0
                                      const slowCount = cmd.slow_tests?.length ?? 0
                                      const hasHygiene = warnCount > 0 || slowCount > 0
                                      const tone =
                                        cmd.status === 'failed'
                                          ? 'crimson'
                                          : cmd.status === 'passed'
                                            ? hasHygiene
                                              ? 'amber'
                                              : 'emerald'
                                            : 'cobalt'
                                      const tip = [
                                        cmd.command,
                                        ...(cmd.hygiene_warnings || []),
                                      ].join('\n')
                                      return (
                                        <span
                                          key={`dev-${cmd.name}-${idx}`}
                                          className={`badge badge-${tone} mono`}
                                          title={tip}
                                        >
                                          {cmd.status === 'running' ? (
                                            <Loader2 size={10} className="spin" />
                                          ) : cmd.status === 'failed' ? (
                                            <XCircle size={10} />
                                          ) : hasHygiene ? (
                                            <AlertTriangle size={10} />
                                          ) : (
                                            <CheckCircle2 size={10} />
                                          )}
                                          <span>{cmd.name}</span>
                                          {cmd.duration_seconds !== null && (
                                            <span>{cmd.duration_seconds.toFixed(1)}s</span>
                                          )}
                                          {slowCount > 0 && (
                                            <span
                                              style={{
                                                display: 'inline-flex',
                                                alignItems: 'center',
                                                gap: 2,
                                              }}
                                            >
                                              <Clock size={10} />
                                              {slowCount}
                                            </span>
                                          )}
                                          {warnCount > 0 && slowCount === 0 && (
                                            <span>· {warnCount} warn</span>
                                          )}
                                        </span>
                                      )
                                    })}
                                  </div>
                                </div>
                              )}

                              {showQaChecks && (
                                <div className="cockpit-gate-row">
                                  <span className="cockpit-gate-label">Tests</span>
                                  <div className="cockpit-gate-pills">
                                    {qaCommands.map((cmd, idx) => {
                                      const warnCount = cmd.hygiene_warnings?.length ?? 0
                                      const slowCount = cmd.slow_tests?.length ?? 0
                                      const hasHygiene = warnCount > 0 || slowCount > 0
                                      const tone =
                                        cmd.status === 'failed'
                                          ? 'crimson'
                                          : cmd.status === 'passed'
                                            ? hasHygiene
                                              ? 'amber'
                                              : 'emerald'
                                            : 'cobalt'
                                      const tip = [
                                        cmd.command,
                                        ...(cmd.hygiene_warnings || []),
                                      ].join('\n')
                                      return (
                                        <span
                                          key={`${cmd.name}-${idx}`}
                                          className={`badge badge-${tone} mono`}
                                          title={tip}
                                        >
                                          {cmd.status === 'running' ? (
                                            <Loader2 size={10} className="spin" />
                                          ) : cmd.status === 'failed' ? (
                                            <XCircle size={10} />
                                          ) : hasHygiene ? (
                                            <AlertTriangle size={10} />
                                          ) : (
                                            <CheckCircle2 size={10} />
                                          )}
                                          <span>{cmd.name}</span>
                                          {cmd.duration_seconds !== null && (
                                            <span>{cmd.duration_seconds.toFixed(1)}s</span>
                                          )}
                                          {slowCount > 0 && (
                                            <span
                                              style={{
                                                display: 'inline-flex',
                                                alignItems: 'center',
                                                gap: 2,
                                              }}
                                            >
                                              <Clock size={10} />
                                              {slowCount}
                                            </span>
                                          )}
                                          {warnCount > 0 && slowCount === 0 && (
                                            <span>· {warnCount} warn</span>
                                          )}
                                        </span>
                                      )
                                    })}
                                  </div>
                                </div>
                              )}

                              {showIntegrity && integrityGuard && (
                                <div className="cockpit-gate-row is-wrap">
                                  <span className="cockpit-gate-label">Integrity</span>
                                  <div className="cockpit-gate-pills">
                                    <span
                                      className={`badge badge-${integrityGuard.passed ? 'emerald' : 'crimson'} mono`}
                                      title={integrityGuard.summary}
                                    >
                                      {integrityGuard.passed ? (
                                        <CheckCircle2 size={10} />
                                      ) : (
                                        <ShieldAlert size={10} />
                                      )}
                                      <span>
                                        {integrityGuard.passed
                                          ? 'Conformance & stubs clean'
                                          : `${integrityGuard.violations.length} violation(s)`}
                                      </span>
                                    </span>
                                  </div>
                                  {!integrityGuard.passed &&
                                    integrityGuard.violations.length > 0 && (
                                      <div className="issue-reason blocker cockpit-integrity-violations">
                                        {integrityGuard.violations.slice(0, 4).map((v, idx) => (
                                          <div key={idx}>
                                            <span className="mono" style={{ fontWeight: 700 }}>
                                              [{v.kind}] {v.file}
                                              {v.line ? `:${v.line}` : ''}:
                                            </span>{' '}
                                            {v.message}
                                          </div>
                                        ))}
                                      </div>
                                    )}
                                </div>
                              )}

                              {showReviewers && routing && activeRun && (
                                <div className="cockpit-gate-row">
                                  <span className="cockpit-gate-label">Reviewers</span>
                                  <div className="cockpit-gate-pills">
                                    {routing.reviewers.map((r) => {
                                      const completed = activeRun.stages.find(
                                        (s) => s.role === r,
                                      )
                                      const isActive = activeRun.current_stage === r
                                      return (
                                        <span
                                          key={r}
                                          className={`badge badge-${
                                            completed
                                              ? statusTone(completed.decision)
                                              : isActive
                                                ? 'cobalt'
                                                : 'slate'
                                          }`}
                                          title={routing.reasons[r] || ''}
                                        >
                                          {isActive && <Loader2 size={10} className="spin" />}
                                          {formatRoleName(r)}
                                          {completed ? ` · ${completed.decision}` : ''}
                                        </span>
                                      )
                                    })}
                                    {routing.adversarial_security_required &&
                                      (() => {
                                        const advDone = activeRun.stages.find(
                                          (s) => s.role === 'adversarial_security',
                                        )
                                        const advActive =
                                          activeRun.current_stage === 'adversarial_security'
                                        return (
                                          <span
                                            className={`badge badge-${
                                              advDone
                                                ? statusTone(advDone.decision)
                                                : advActive
                                                  ? 'ochre'
                                                  : 'cobalt'
                                            }`}
                                            title={(
                                              routing.adversarial_security_reasons || []
                                            ).join('; ')}
                                          >
                                            {advActive ? (
                                              <Loader2 size={10} className="spin" />
                                            ) : (
                                              <Sparkles size={10} />
                                            )}
                                            Security audit (Frontier)
                                            {advDone ? ` · ${advDone.decision}` : ''}
                                          </span>
                                        )
                                      })()}
                                    {routing.protected_paths_hit.length > 0 && (
                                      <span className="badge badge-amber">
                                        <ShieldAlert size={10} />
                                        Protected path
                                      </span>
                                    )}
                                  </div>
                                </div>
                              )}
                            </div>
                          </div>
                        )}
                      </div>
                    )}

                    {selectedStageRecords.length > 0 && (
                      <div className="monitor-stage-popover-list">
                        {[...selectedStageRecords].reverse().map((rec, i) => (
                          <div key={`${rec.timestamp}-${i}`} className="monitor-stage-record">
                            <div className="monitor-stage-record-head">
                              <span style={{ fontWeight: 600, fontSize: 12.5 }}>
                                {formatRoleName(rec.role)}
                              </span>
                              <span className={`badge badge-${statusTone(rec.decision)}`}>
                                {formatStageDecision(rec.decision)}
                              </span>
                              {rec.model && (
                                <span
                                  className="mono"
                                  style={{ fontSize: 11.5, color: 'var(--text-muted)' }}
                                >
                                  {rec.model}
                                </span>
                              )}
                              <span
                                className="mono"
                                style={{
                                  fontSize: 11.5,
                                  color: 'var(--text-muted)',
                                  marginLeft: 'auto',
                                }}
                              >
                                {formatTokens(uncachedTokens(rec.usage))} tok ·{' '}
                                {formatUsd(rec.usage.estimated_cost_usd)} ·{' '}
                                {formatTimeShort(rec.timestamp)}
                              </span>
                            </div>
                            {rec.summary && (
                              <p className="monitor-stage-record-summary">{rec.summary}</p>
                            )}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              )
            })()}

          {/* Pop-Down Outcome Detail Overlay (when idle & user clicked Details) */}
          {!activeRun &&
            runtime.last_run &&
            briefingExpanded &&
            (() => {
              const outcome = buildRunOutcomeBriefing(runtime.last_run)
              return (
                <div
                  className="cockpit-stage-overlay"
                  role="region"
                  aria-label="Last run outcome details"
                >
                  <div className="cockpit-stage-overlay-head">
                    <div className="cockpit-stage-overlay-title">
                      <strong>Run #{runtime.last_run.issue_number} Outcome</strong>
                      <span className={`badge badge-${statusTone(runtime.last_run.final_status)}`}>
                        {formatStatusLabel(runtime.last_run.final_status)}
                      </span>
                    </div>
                    <button
                      type="button"
                      className="cockpit-pod-action"
                      onClick={() => setBriefingExpanded(false)}
                      aria-label="Close outcome details"
                    >
                      <span>Close</span>
                      <X size={12} />
                    </button>
                  </div>
                  <div className="cockpit-stage-overlay-body">
                    {outcome.detail && (
                      <p className="cockpit-exec-summary-detail">{outcome.detail}</p>
                    )}
                    {outcome.nextStep && (
                      <p className="cockpit-exec-summary-next">
                        <span>Next:</span> {outcome.nextStep}
                      </p>
                    )}
                  </div>
                </div>
              )
            })()}
        </div>

        {/* Band 3: Primary 3-Bay Instrument Cluster (Tachometer | Run Guardrails | Host Engine) */}
        <div className="cockpit-gauges-wrap">
          {(isStageOverlayOpen || (!activeRun && Boolean(runtime.last_run) && briefingExpanded)) && (
            <button
              type="button"
              className="cockpit-gauge-scrim"
              onClick={() => {
                setSelectedStageKey(null)
                setBriefingExpanded(false)
              }}
              aria-label="Close stage details and return to gauges"
            />
          )}
          <div className="cockpit-gauge-bank">
          {/* Bay 1: Inference Speed Tachometer */}
          <ThroughputGauge
            live={activeRun?.throughput}
            completed={runtime.last_run?.throughput}
            isActive={Boolean(activeRun)}
            issueNumber={activeRun?.issue_number ?? runtime.last_run?.issue_number}
            modelName={activeRun?.active_model}
            cluster
          />

          {/* Bay 2: Run Guardrails & Fuel Mix (4 precision arc dials + Local/Frontier bar) */}
          <div className="cockpit-bay cockpit-bay-guardrails" aria-label="Run guardrail gauges">
            <div className="cockpit-bay-head">
              <span className="cockpit-bay-kicker">
                <Gauge size={12} color="var(--tone-cobalt-fg)" />
                <span>Run Guardrails</span>
              </span>
              {hasProvenance && liveProvenance ? (
                <span className="mono cockpit-bay-sub" title="Local vs Frontier share">
                  Local {Math.round(liveProvenance.local_share_pct)}%
                </span>
              ) : (
                <span className="mono cockpit-bay-sub">Per-issue caps</span>
              )}
            </div>

            <div className="cockpit-dial-grid">
              {/* Token Budget Dial */}
              <div
                className="cockpit-dial-cell"
                title={
                  activeCachedTokens > 0
                    ? `Uncached: ${formatTokens(activeTokens)} / ${formatTokens(maxTokens)} · Total: ${formatTokens(activeTotalTokens)} (${formatTokens(activeCachedTokens)} cached)`
                    : `Uncached tokens: ${formatTokens(activeTokens)} / ${formatTokens(maxTokens)}`
                }
              >
                <ClusterArcDial
                  percent={tokenPct}
                  tone={budgetTone(tokenPct)}
                  label="Token budget"
                />
                <div className="cockpit-dial-info">
                  <div className="cockpit-dial-top">
                    <span className="cockpit-dial-label">TOKENS</span>
                  </div>
                  <div className="cockpit-dial-sub mono">
                    {formatTokens(activeTokens)} / {formatTokens(maxTokens)}
                  </div>
                  {activeCachedTokens > 0 && (
                    <div className="cockpit-dial-micro mono">
                      +{formatTokens(activeCachedTokens)} cached
                    </div>
                  )}
                </div>
              </div>

              {/* Cost Budget Dial */}
              <div
                className="cockpit-dial-cell"
                title={`Estimated cost: ${formatUsd(activeCost)} / ${formatUsd(maxCost)}`}
              >
                <ClusterArcDial
                  percent={costPct}
                  tone={budgetTone(costPct)}
                  label="Estimated cost"
                />
                <div className="cockpit-dial-info">
                  <div className="cockpit-dial-top">
                    <span className="cockpit-dial-label">COST</span>
                  </div>
                  <div className="cockpit-dial-sub mono">
                    {formatUsd(activeCost)} / {formatUsd(maxCost)}
                  </div>
                </div>
              </div>

              {/* Time Budget Dial */}
              <div
                className="cockpit-dial-cell"
                title={`Wall time: ${formatSecs(totalRunSecs)} / ${maxWallSecs > 0 ? formatSecs(maxWallSecs) : '∞'}`}
              >
                <ClusterArcDial
                  percent={timePct}
                  tone={budgetTone(timePct)}
                  label="Time budget"
                />
                <div className="cockpit-dial-info">
                  <div className="cockpit-dial-top">
                    <span className="cockpit-dial-label">TIME</span>
                  </div>
                  <div className="cockpit-dial-sub mono">
                    {formatSecs(totalRunSecs)} / {maxWallSecs > 0 ? formatSecs(maxWallSecs) : '∞'}
                  </div>
                </div>
              </div>

              {/* Rework / Retry Guard Dial */}
              <div
                className="cockpit-dial-cell"
                title="Stops the run if the same failure repeats without forward progress"
              >
                <ClusterArcDial
                  percent={reworkPct}
                  valueText={
                    maxRework > 0
                      ? `${activeRework}/${maxRework}`
                      : `${activeStagnant}/${maxStagnant}`
                  }
                  tone={reworkTone}
                  label={maxRework > 0 ? 'Rework cycles' : 'Retry guard'}
                />
                <div className="cockpit-dial-info">
                  <div className="cockpit-dial-top">
                    <span className="cockpit-dial-label">
                      {maxRework > 0 ? 'REWORK' : 'GUARD'}
                    </span>
                  </div>
                  <div className="cockpit-dial-sub mono">
                    {maxRework > 0
                      ? `${activeRework} of ${maxRework} cycles`
                      : `stagnant ${activeStagnant}/${maxStagnant}`}
                  </div>
                </div>
              </div>
            </div>

            {hasProvenance && liveProvenance && (
              <div className="cockpit-mix-strip" id="live-provenance-split">
                <div className="cockpit-mix-head mono">
                  <span>
                    Local {liveProvenance.local_calls} ({formatTokens(liveProvenance.local_uncached_tokens)})
                  </span>
                  <span>
                    Frontier {liveProvenance.frontier_calls} ({formatTokens(liveProvenance.frontier_uncached_tokens)})
                    {liveProvenance.frontier_calls > 0 &&
                      (() => {
                        const breakdown = formatFrontierPurposeSummary(
                          liveProvenance.frontier_calls_by_purpose,
                        )
                        return breakdown ? ` · ${breakdown}` : ''
                      })()}
                  </span>
                </div>
                <div className="provenance-bar">
                  <div
                    className="provenance-bar-local"
                    style={{ width: `${liveProvenance.local_share_pct}%` }}
                  />
                  {liveProvenance.frontier_share_pct > 0 && (
                    <div
                      className="provenance-bar-frontier"
                      style={{ width: `${liveProvenance.frontier_share_pct}%` }}
                    />
                  )}
                </div>
              </div>
            )}
          </div>

          {/* Bay 3: Host / Engine Telemetry Dials (clickable for full overlay) */}
          <ServerTelemetryClusterPod
            stats={systemStats}
            connected={connected}
            onRefresh={onRefreshSystemStats}
            refreshing={refreshingSystemStats}
          />
          </div>
        </div>
      </div>

      {/* Right-Edge Anchored Vertical Pop-Out Tabs & Resizable Dock Panel */}
      <aside
        className={`cockpit-edge-dock ${streamDrawerTab ? 'is-open' : ''}`}
        aria-label="Live streams and retry history dock"
      >
        <div
          className="cockpit-edge-tabs"
          role="tablist"
          aria-label="Side telemetry panels"
          aria-orientation="vertical"
        >
          <button
            id="btn-open-activity-drawer"
            type="button"
            role="tab"
            aria-selected={streamDrawerTab === 'activity'}
            className={`cockpit-edge-tab ${streamDrawerTab === 'activity' ? 'is-active' : ''}`}
            onClick={() => toggleDockTab('activity')}
            title="Toggle live activity stream panel"
          >
            <Activity size={13} className="cockpit-edge-tab-icon" />
            <span className="cockpit-edge-tab-label">Activity</span>
            {recentActivities.length > 0 && (
              <span className="cockpit-edge-tab-count mono">{recentActivities.length}</span>
            )}
          </button>

          <button
            id="btn-open-logs-drawer"
            type="button"
            role="tab"
            aria-selected={streamDrawerTab === 'logs'}
            className={`cockpit-edge-tab ${streamDrawerTab === 'logs' ? 'is-active' : ''}`}
            onClick={() => toggleDockTab('logs')}
            title="Toggle live logs panel"
          >
            <Terminal size={13} className="cockpit-edge-tab-icon" />
            <span className="cockpit-edge-tab-label">Logs</span>
            {runtime.recent_logs.length > 0 && (
              <span className="cockpit-edge-tab-count mono">{runtime.recent_logs.length}</span>
            )}
          </button>

          {(retryCount > 0 || Boolean(activeRun)) && (
            <button
              id="btn-open-retries-drawer"
              type="button"
              role="tab"
              aria-selected={streamDrawerTab === 'retries'}
              className={`cockpit-edge-tab is-muted-tab ${streamDrawerTab === 'retries' ? 'is-active' : ''}`}
              onClick={() => toggleDockTab('retries')}
              title="Toggle build retries & rework log"
            >
              <RotateCcw size={13} className="cockpit-edge-tab-icon" />
              <span className="cockpit-edge-tab-label">Retries</span>
              {retryCount > 0 && (
                <span className="cockpit-edge-tab-count mono">{retryCount}</span>
              )}
            </button>
          )}
        </div>

        {streamDrawerTab && (
          <div
            className={`cockpit-dock-panel ${isResizingDock ? 'is-resizing' : ''}`}
            style={{ width: dockWidth }}
            role="tabpanel"
            aria-label={
              streamDrawerTab === 'activity'
                ? 'Live activity stream'
                : streamDrawerTab === 'logs'
                  ? 'Live logs'
                  : 'Build retries and rework history'
            }
          >
            <div
              className={`cockpit-dock-resizer ${isResizingDock ? 'is-dragging' : ''}`}
              role="separator"
              aria-orientation="vertical"
              aria-label="Resize side panel width"
              aria-valuenow={dockWidth}
              aria-valuemin={MIN_DOCK_WIDTH}
              aria-valuemax={MAX_DOCK_WIDTH}
              tabIndex={0}
              title="Drag to resize · Double-click to reset width"
              onPointerDown={handleDockResizeStart}
              onPointerMove={handleDockResizeMove}
              onPointerUp={handleDockResizeEnd}
              onPointerCancel={handleDockResizeEnd}
              onDoubleClick={handleDockResizeReset}
              onKeyDown={(e) => {
                if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
                  e.preventDefault()
                  const delta = e.key === 'ArrowLeft' ? 32 : -32
                  const next = clampDockWidth(dockWidth + delta)
                  dockWidthRef.current = next
                  setDockWidth(next)
                  persistDockWidth(next)
                }
              }}
            >
              <span className="cockpit-dock-resizer-grip" aria-hidden="true" />
            </div>

            <div className="cockpit-dock-header">
              <div className="cockpit-dock-title-group">
                {streamDrawerTab === 'activity' ? (
                  <>
                    <Activity size={14} color="var(--tone-cobalt-fg)" />
                    <strong>Activity</strong>
                    <span className="tab-count">{recentActivities.length}</span>
                  </>
                ) : streamDrawerTab === 'logs' ? (
                  <>
                    <Terminal size={14} color="var(--tone-cobalt-fg)" />
                    <strong>Logs</strong>
                    <span className="tab-count">{runtime.recent_logs.length}</span>
                  </>
                ) : (
                  <>
                    <RotateCcw size={14} color="var(--text-muted)" />
                    <strong>Retries & Rework</strong>
                    <span className="tab-count">{retryCount}</span>
                  </>
                )}
              </div>

              <div className="cockpit-dock-actions">
                {isResizingDock && (
                  <span className="mono cockpit-dock-width-readout">{dockWidth}px</span>
                )}
                {streamDrawerTab === 'logs' && (
                  <label className="checkbox-row" style={{ fontSize: 12 }}>
                    <input
                      type="checkbox"
                      checked={autoScroll}
                      onChange={(e) => setAutoScroll(e.target.checked)}
                    />
                    <span>Auto-scroll</span>
                  </label>
                )}
                {streamDrawerTab === 'activity' && (
                  <span className="cockpit-dock-hint">Newest first</span>
                )}
                {streamDrawerTab === 'retries' && retryCount > 0 && (
                  <span className="cockpit-dock-hint">Latest first</span>
                )}
                <button
                  type="button"
                  className="btn btn-sm btn-icon btn-ghost"
                  onClick={() => setStreamDrawerTab(null)}
                  aria-label="Collapse side panel"
                  title="Collapse panel (Esc)"
                >
                  <X size={15} />
                </button>
              </div>
            </div>

            <div className="cockpit-dock-body">
              {streamDrawerTab === 'activity' ? (
                recentActivities.length === 0 ? (
                  <div className="cockpit-dock-empty">
                    No activity recorded for the active run yet.
                  </div>
                ) : (
                  <div className="activity-feed monitor-drawer-activity" id="live-activity-feed">
                    {recentActivities.map((item, idx) => (
                      <div key={idx} className="activity-row">
                        <div className="activity-left">
                          <span className="mono activity-time">
                            {formatTimeShort(item.timestamp)}
                          </span>
                          <span
                            className={`badge badge-${
                              item.status === 'error'
                                ? 'crimson'
                                : item.kind === 'frontier' || item.status === 'warn'
                                  ? 'amber'
                                  : item.kind === 'tool'
                                    ? 'slate'
                                    : item.kind === 'qa' || item.kind === 'check'
                                      ? 'teal'
                                      : 'emerald'
                            }`}
                          >
                            {item.kind === 'llm'
                              ? 'model'
                              : item.kind === 'tool'
                                ? 'tool'
                                : item.kind}
                          </span>
                          <span className="activity-role">{formatRoleName(item.role)}</span>
                          <span className="mono activity-label" title={item.label}>
                            {item.label}
                          </span>
                          {item.detail && (
                            <span className="activity-detail" title={item.detail}>
                              {item.detail}
                            </span>
                          )}
                        </div>
                        <div className="mono activity-right">
                          {typeof item.tokens_per_second === 'number' &&
                            item.tokens_per_second > 0 && (
                              <span style={{ color: 'var(--tone-emerald-fg)', fontWeight: 600 }}>
                                {formatTps(item.tokens_per_second)} t/s
                              </span>
                            )}
                          {typeof item.tokens === 'number' && item.tokens > 0 && (
                            <span>+{formatTokens(item.tokens)} tok</span>
                          )}
                          {typeof item.elapsed_seconds === 'number' && (
                            <span>{item.elapsed_seconds.toFixed(1)}s</span>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                )
              ) : streamDrawerTab === 'logs' ? (
                <div className="log-terminal monitor-drawer-logs" ref={logRef}>
                  {runtime.recent_logs.length === 0 ? (
                    <div style={{ color: '#7b8498' }}>
                      No logs yet. Select Run next or start an issue to see live output.
                    </div>
                  ) : (
                    runtime.recent_logs.map((entry, idx) => (
                      <div key={idx} className="log-line">
                        <span className="log-time">{formatTimeShort(entry.timestamp)}</span>
                        <span className={`log-level ${entry.level}`}>{entry.level}</span>
                        <span className="log-msg">{entry.message}</span>
                      </div>
                    ))
                  )}
                </div>
              ) : (
                <div className="cockpit-retry-list">
                  {hasReworkContext && activeRun && (
                    <div className="cockpit-retry-card is-context" id="rework-context-card">
                      <button
                        type="button"
                        className="cockpit-retry-toggle"
                        disabled={!activeRun.rework_reason_detail}
                        onClick={() => setReworkContextExpanded((v) => !v)}
                        aria-expanded={reworkContextExpanded}
                      >
                        <AlertTriangle
                          size={13}
                          color="var(--tone-amber-fg)"
                          style={{ flexShrink: 0 }}
                        />
                        <strong className="cockpit-retry-tag">
                          Rework context
                          {activeRun.existing_pr_number
                            ? ` · PR #${activeRun.existing_pr_number}`
                            : ''}
                        </strong>
                        <span className="cockpit-retry-summary">
                          {activeRun.rework_reason_summary}
                        </span>
                        {activeRun.rework_reason_detail && (
                          <span className="cockpit-retry-chevron">
                            <span>{reworkContextExpanded ? 'Hide' : 'Details'}</span>
                            {reworkContextExpanded ? (
                              <ChevronDown size={12} />
                            ) : (
                              <ChevronRight size={12} />
                            )}
                          </span>
                        )}
                      </button>
                      {reworkContextExpanded && activeRun.rework_reason_detail && (
                        <pre className="cockpit-retry-details mono">
                          {activeRun.rework_reason_detail}
                        </pre>
                      )}
                    </div>
                  )}

                  {reworkEvents.length === 0 && !hasReworkContext ? (
                    <div className="cockpit-dock-empty">
                      No build retries or rework cycles recorded for this run.
                    </div>
                  ) : (
                    reworkEvents
                      .map((rw, idx) => ({ rw, idx }))
                      .reverse()
                      .map(({ rw, idx }) => {
                        const summaryText = summarizeReworkEvent(rw)
                        const detailText = (rw.feedback || '').trim()
                        const hasMoreDetail =
                          detailText.length > 0 && detailText !== summaryText
                        const isOpen = !!expandedReworkIdx[idx]
                        return (
                          <div key={idx} className="cockpit-retry-card">
                            <button
                              type="button"
                              className="cockpit-retry-toggle"
                              disabled={!hasMoreDetail}
                              onClick={() =>
                                setExpandedReworkIdx((prev) => ({
                                  ...prev,
                                  [idx]: !prev[idx],
                                }))
                              }
                              aria-expanded={isOpen}
                            >
                              <RotateCcw
                                size={12}
                                color="var(--text-muted)"
                                style={{ flexShrink: 0 }}
                              />
                              <strong className="cockpit-retry-tag">
                                {rw.is_dev_retry
                                  ? `Build retry #${rw.dev_retry_cycles || idx + 1}`
                                  : `Rework #${rw.rework_cycles} · ${formatRoleName(rw.rejecting_gate)}`}
                              </strong>
                              <span className="cockpit-retry-summary" title={summaryText}>
                                {summaryText}
                              </span>
                              {hasMoreDetail && (
                                <span className="cockpit-retry-chevron">
                                  <span>{isOpen ? 'Hide' : 'Details'}</span>
                                  {isOpen ? (
                                    <ChevronDown size={12} />
                                  ) : (
                                    <ChevronRight size={12} />
                                  )}
                                </span>
                              )}
                            </button>
                            {isOpen && hasMoreDetail && (
                              <pre className="cockpit-retry-details mono">{detailText}</pre>
                            )}
                          </div>
                        )
                      })
                  )}
                </div>
              )}
            </div>
          </div>
        )}
      </aside>
    </section>
  )
})
