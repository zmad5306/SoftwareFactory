import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Cpu,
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
import { memo, useEffect, useRef, useState } from 'react'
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
import { ServerTelemetryGaugeBar } from './ServerStatsPanel'
import { ThroughputGauge } from './ThroughputGauge'
import { SandboxBackendBadge } from './UIVerificationPanel'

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
  const [streamDrawerTab, setStreamDrawerTab] = useState<'activity' | 'logs' | null>(null)
  const [selectedStageKey, setSelectedStageKey] = useState<string | null>(null)
  const [briefingExpanded, setBriefingExpanded] = useState(false)
  const [historyOpenForIssue, setHistoryOpenForIssue] = useState<number | null>(null)
  const [expandedReworkIdx, setExpandedReworkIdx] = useState<Record<number, boolean>>({})
  const [reworkContextExpanded, setReworkContextExpanded] = useState(false)
  const [nowMs, setNowMs] = useState(() => Date.now())
  const logRef = useRef<HTMLDivElement | null>(null)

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
    if (streamDrawerTab === 'logs' && autoScroll && logRef.current) {
      logRef.current.scrollTop = logRef.current.scrollHeight
    }
  }, [runtime.recent_logs.length, autoScroll, streamDrawerTab])

  useEffect(() => {
    if (!streamDrawerTab && !selectedStageKey) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      if (streamDrawerTab) {
        e.stopPropagation()
        setStreamDrawerTab(null)
      } else if (selectedStageKey) {
        e.stopPropagation()
        setSelectedStageKey(null)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [streamDrawerTab, selectedStageKey])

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

  const stageRecordsByKey = new Map<string, ActiveStageRecord[]>()
  for (const rec of activeRun?.stages ?? []) {
    const key = normalizeStageKey(rec.stage || rec.role)
    const list = stageRecordsByKey.get(key)
    if (list) list.push(rec)
    else stageRecordsByKey.set(key, [rec])
  }
  const selectedStageRecords = selectedStageKey
    ? stageRecordsByKey.get(selectedStageKey) ?? []
    : []
  const selectedStageMeta = selectedStageKey
    ? PIPELINE_STAGES.find((s) => s.key === selectedStageKey) ?? null
    : null

  const previewActivities = recentActivities.slice(0, 4)
  const previewLogs = runtime.recent_logs.slice(-4)

  const hasProvenance = Boolean(
    liveProvenance &&
      (liveProvenance.local_calls > 0 ||
        liveProvenance.frontier_calls > 0 ||
        liveProvenance.local_uncached_tokens > 0 ||
        liveProvenance.frontier_uncached_tokens > 0 ||
        liveProvenance.used_fallback_unblock ||
        liveProvenance.used_adversarial_security),
  )
  const hasThroughput = Boolean(
    activeRun ||
      (runtime.last_run?.throughput &&
        (runtime.last_run.throughput.avg_tokens_per_second > 0 ||
          runtime.last_run.throughput.max_tokens_per_second > 0)),
  )
  const hasHeroMain = Boolean(activeRun || runtime.last_run)

  const renderBudgetMeters = (compact: boolean) => (
    <div className={`budget-grid ${compact ? 'is-compact' : ''}`}>
      <div
        className="meter-box"
        title={
          activeCachedTokens > 0
            ? `Uncached: ${formatTokens(activeTokens)} / ${formatTokens(maxTokens)} · Total: ${formatTokens(activeTotalTokens)} (${formatTokens(activeCachedTokens)} cached)`
            : `Uncached tokens: ${formatTokens(activeTokens)} / ${formatTokens(maxTokens)}`
        }
      >
        <div className="meter-head">
          <span>Token budget</span>
          <span className="mono">
            {formatTokens(activeTokens)} / {formatTokens(maxTokens)}
          </span>
        </div>
        <div className="meter-track">
          <div
            className={`meter-fill ${tokenPct > 85 ? 'danger' : tokenPct > 65 ? 'warn' : ''}`}
            style={{ width: `${tokenPct}%` }}
          />
        </div>
        {activeCachedTokens > 0 && (
          <div className="meter-sub mono">
            ({formatTokens(activeTotalTokens)} total · {formatTokens(activeCachedTokens)} cached)
          </div>
        )}
      </div>

      <div className="meter-box">
        <div className="meter-head">
          <span>Estimated cost</span>
          <span className="mono">
            {formatUsd(activeCost)} / {formatUsd(maxCost)}
          </span>
        </div>
        <div className="meter-track">
          <div
            className={`meter-fill ${costPct > 85 ? 'danger' : costPct > 65 ? 'warn' : ''}`}
            style={{ width: `${costPct}%` }}
          />
        </div>
      </div>

      <div className="meter-box">
        <div className="meter-head">
          <span>Time budget</span>
          <span className="mono">
            {formatSecs(totalRunSecs)} / {maxWallSecs > 0 ? formatSecs(maxWallSecs) : '∞'}
          </span>
        </div>
        <div className="meter-track">
          <div
            className={`meter-fill ${timePct > 85 ? 'danger' : timePct > 65 ? 'warn' : ''}`}
            style={{ width: `${timePct}%` }}
          />
        </div>
      </div>

      <div
        className="meter-box"
        title="Stops the run if the same failure repeats without forward progress"
      >
        <div className="meter-head">
          <span>{maxRework > 0 ? 'Rework cycles' : 'Retry guard'}</span>
          <span className="mono">
            {maxRework > 0
              ? `${activeRework} / ${maxRework}`
              : `${activeStagnant} / ${maxStagnant} · #${activeRework}`}
          </span>
        </div>
        <div className="meter-track">
          <div
            className={`meter-fill ${
              (maxRework > 0
                ? activeRework >= maxRework
                : maxStagnant > 0 && activeStagnant >= maxStagnant)
                ? 'danger'
                : (maxRework > 0 ? activeRework > 0 : activeStagnant > 0)
                  ? 'warn'
                  : ''
            }`}
            style={{ width: `${reworkPct}%` }}
          />
        </div>
      </div>
    </div>
  )

  return (
    <section aria-label="Live monitor" className="monitor-grid">
      {/* Above the fold: Mission Control Hero (run identity, pipeline stepper, live execution + budgets/speed) */}
      <div className="panel monitor-hero-panel">
        <div className="panel-header monitor-run-header">
          <div className="monitor-run-title-group">
            <div className="monitor-run-title-row">
              {isBusy ? (
                <Loader2
                  size={16}
                  className="spin"
                  color={isFallbackActive ? 'var(--tone-amber-fg)' : 'var(--tone-cobalt-fg)'}
                  style={{ flexShrink: 0 }}
                />
              ) : (
                <CheckCircle2
                  size={16}
                  color="var(--tone-emerald-fg)"
                  style={{ flexShrink: 0 }}
                />
              )}
              <h1 className="monitor-run-title">
                {activeRun
                  ? `Running #${activeRun.issue_number}: ${activeRun.issue_title}`
                  : runtime.last_run
                    ? `Last run: #${runtime.last_run.issue_number} — ${runtime.last_run.issue_title}`
                    : 'Idle — no active run'}
              </h1>
            </div>

            {monitoredParentStory && (
              <div id="live-parent-story-ref" className="monitor-parent-story-ref">
                <GitBranch
                  size={13}
                  color="var(--tone-teal-fg)"
                  style={{ flexShrink: 0 }}
                />
                <span>Parent story:</span>
                <button
                  type="button"
                  className="link-btn"
                  style={{
                    fontWeight: 600,
                    textAlign: 'left',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 5,
                  }}
                  onClick={() => onSelectIssue?.(monitoredParentStory.number)}
                  title={`Open parent story #${monitoredParentStory.number}`}
                >
                  <span className="mono">#{monitoredParentStory.number}</span>
                  <span>{monitoredParentStory.title}</span>
                </button>
                {monitoredParentStory.sub_issue_progress &&
                  monitoredParentStory.sub_issue_progress.total > 0 && (
                    <span className="badge badge-teal mono">
                      {monitoredTaskIndex > 0
                        ? `Task ${monitoredTaskIndex}/${monitoredParentStory.sub_issue_progress.total} · `
                        : ''}
                      {monitoredParentStory.sub_issue_progress.done}/
                      {monitoredParentStory.sub_issue_progress.total} done
                    </span>
                  )}
              </div>
            )}
          </div>

          <div className="monitor-run-meta">
            {activeRun ? (
              <>
                {hasPriorHistory && monitoredIssueNumber != null && (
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
                <RouterBadge
                  id="live-router-badge"
                  decisions={activeRun.router_decisions}
                />
                <span className="badge badge-cobalt mono">{activeRun.profile}</span>
                {activeRun.sandbox_backend && (
                  <SandboxBackendBadge
                    backend={activeRun.sandbox_backend}
                    services={activeRun.sandbox_services}
                  />
                )}
                <span
                  className={`badge badge-${heartbeatTone} mono`}
                  id="live-heartbeat-badge"
                  title="Time since last model response, tool call, or stage event"
                >
                  <Activity size={11} />
                  {heartbeatLabel}
                </span>
                <span className="mono" style={{ fontSize: 12, color: 'var(--text-muted)' }}>
                  {formatSecs(totalRunSecs)}
                </span>
              </>
            ) : runtime.last_run ? (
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
                {runtime.last_run.provenance && (() => {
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
                <span className={`badge badge-${statusTone(runtime.last_run.final_status)}`}>
                  {formatStatusLabel(runtime.last_run.final_status)}
                </span>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => onInspectRun(runtime.last_run!.run_id)}
                >
                  View run
                </button>
              </>
            ) : null}

            <span className="monitor-header-sep" aria-hidden="true" />

            <button
              id="btn-open-activity-drawer"
              type="button"
              className={`btn btn-sm ${streamDrawerTab === 'activity' ? 'btn-primary' : ''}`}
              onClick={() =>
                setStreamDrawerTab((prev) => (prev === 'activity' ? null : 'activity'))
              }
              title="Open live activity stream drawer"
            >
              <Activity size={13} />
              <span>Activity</span>
              {recentActivities.length > 0 && (
                <span className="tab-count">{recentActivities.length}</span>
              )}
            </button>

            <button
              id="btn-open-logs-drawer"
              type="button"
              className={`btn btn-sm ${streamDrawerTab === 'logs' ? 'btn-primary' : ''}`}
              onClick={() => setStreamDrawerTab((prev) => (prev === 'logs' ? null : 'logs'))}
              title="Open live logs drawer"
            >
              <Terminal size={13} />
              <span>Logs</span>
              {runtime.recent_logs.length > 0 && (
                <span className="tab-count">{runtime.recent_logs.length}</span>
              )}
            </button>
          </div>
        </div>

        <div className="panel-body monitor-hero-body">
          {/* Issue History always opens in a clean, spacious modal */}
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

          {/* Compact Visual Pipeline Stage Stepper (completed stages clickable for drill-down) */}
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
                const stageRecords = stageRecordsByKey.get(stage.key) ?? []
                const hasDetails = stageRecords.length > 0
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

                const content = (
                  <>
                    <span className="stage-node-index">
                      {String(idx + 1).padStart(2, '0')}
                    </span>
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
                  </>
                )

                if (hasDetails) {
                  return (
                    <button
                      key={stage.key}
                      type="button"
                      className={`stage-node is-interactive ${nodeClass} ${isSelected ? 'is-selected' : ''}`}
                      onClick={() =>
                        setSelectedStageKey((prev) => (prev === stage.key ? null : stage.key))
                      }
                      aria-expanded={isSelected}
                      title={`${stage.label} — click to inspect ${stageRecords.length} stage ${stageRecords.length === 1 ? 'record' : 'records'}`}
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

            {selectedStageMeta && selectedStageRecords.length > 0 && (
              <div className="monitor-stage-popover" role="region" aria-label={`${selectedStageMeta.short} stage details`}>
                <div className="monitor-stage-popover-head">
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                    <strong style={{ fontSize: 13 }}>{selectedStageMeta.label}</strong>
                    <span className="badge badge-slate mono">
                      {selectedStageRecords.length}{' '}
                      {selectedStageRecords.length === 1 ? 'entry' : 'entries'}
                    </span>
                  </div>
                  <button
                    type="button"
                    className="btn btn-sm btn-icon btn-ghost"
                    onClick={() => setSelectedStageKey(null)}
                    aria-label="Close stage details"
                  >
                    <X size={13} />
                  </button>
                </div>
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
                          <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                            {rec.model}
                          </span>
                        )}
                        <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)', marginLeft: 'auto' }}>
                          {formatTokens(uncachedTokens(rec.usage))} tok · {formatUsd(rec.usage.estimated_cost_usd)} ·{' '}
                          {formatTimeShort(rec.timestamp)}
                        </span>
                      </div>
                      {rec.summary && (
                        <p className="monitor-stage-record-summary">{rec.summary}</p>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>

          {hasHeroMain ? (
            <div className="monitor-hero-grid">
              {/* Left: Critical live execution focus (active stage, concise status, rework context) */}
              <div className="monitor-hero-main">
                {/* Active stage card */}
                {activeRun && (
                  <div
                    className={`progress-hero ${isFallbackActive ? 'is-fallback' : ''}`}
                    id="active-progress-card"
                    style={{ marginBottom: 0 }}
                  >
                    <div className="progress-hero-top">
                      <div
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          gap: 9,
                          minWidth: 0,
                          flexWrap: 'wrap',
                        }}
                      >
                        {isFallbackActive ? (
                          <Sparkles
                            size={15}
                            color="var(--tone-amber-fg)"
                            style={{ flexShrink: 0 }}
                          />
                        ) : activeRun.current_phase === 'tool_running' ? (
                          <Wrench size={15} color="var(--tone-cobalt-fg)" style={{ flexShrink: 0 }} />
                        ) : activeRun.current_phase === 'qa_command' ||
                          activeRun.current_phase === 'dev_command' ? (
                          <Terminal size={15} color="var(--tone-teal-fg)" style={{ flexShrink: 0 }} />
                        ) : activeRun.current_phase === 'json_repair' ||
                          activeRun.current_phase === 'dev_fixing' ? (
                          <AlertTriangle
                            size={15}
                            color="var(--tone-amber-fg)"
                            style={{ flexShrink: 0 }}
                          />
                        ) : (
                          <Cpu size={15} color="var(--tone-cobalt-fg)" style={{ flexShrink: 0 }} />
                        )}
                        <strong style={{ fontSize: 13.5 }}>
                          {formatRoleName(activeRun.current_stage)}
                        </strong>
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
                            className="mono"
                            style={{
                              fontSize: 11.5,
                              color: 'var(--text-muted)',
                              overflowWrap: 'anywhere',
                            }}
                          >
                            {activeRun.active_model}
                          </span>
                        )}
                      </div>

                      <div
                        className="mono"
                        style={{
                          fontSize: 12,
                          color: 'var(--text-secondary)',
                          display: 'flex',
                          gap: 10,
                          flexWrap: 'wrap',
                        }}
                      >
                        {maxSteps > 0 && (
                          <span>
                            Step {stepNum}/{maxSteps}
                          </span>
                        )}
                        <span>Action {formatSecs(actionSecs)}</span>
                        <span>Stage {formatSecs(stageSecs)}</span>
                      </div>
                    </div>

                    <div className="progress-hero-action mono">
                      <Loader2 size={13} className="spin" style={{ flexShrink: 0 }} />
                      <span>{activeRun.current_action || 'Running stage...'}</span>
                    </div>

                    {maxSteps > 0 && (
                      <div className="meter-track" style={{ marginTop: 8 }}>
                        <div
                          className="meter-fill"
                          style={{ width: `${Math.max(4, stepPct)}%` }}
                        />
                      </div>
                    )}

                    {/* Multi-step Build progress pills */}
                    {(activeRun.build_steps?.length ?? 0) >= 2 && (
                      <div
                        className="qa-pill-row"
                        style={{ marginTop: 8 }}
                        data-testid="live-build-steps-row"
                      >
                        <span
                          style={{
                            fontSize: 11.5,
                            color: 'var(--text-muted)',
                            fontWeight: 600,
                          }}
                        >
                          Build steps
                        </span>
                        {(activeRun.build_steps ?? []).map((bs) => {
                          const tone =
                            bs.status === 'completed'
                              ? 'emerald'
                              : bs.status === 'active'
                                ? 'cobalt'
                                : bs.status === 'failed'
                                  ? 'crimson'
                                  : 'slate'
                          const indicator =
                            bs.status === 'completed'
                              ? '✓'
                              : bs.status === 'active'
                                ? '▶'
                                : bs.status === 'failed'
                                  ? '✗'
                                  : '○'
                          return (
                            <span
                              key={`build-step-${bs.step_id}-${bs.index}`}
                              className={`badge badge-${tone} mono`}
                              title={`${bs.step_id}: ${bs.title} (${bs.status})`}
                            >
                              <span>{indicator}</span>
                              <span>
                                Step {bs.index}/{bs.total}: {bs.title}
                              </span>
                            </span>
                          )
                        })}
                      </div>
                    )}

                    {/* Live build / post-unblock local checks */}
                    {devCommands.length > 0 &&
                      (activeRun.current_stage === 'build' ||
                        activeRun.current_stage === 'developer' ||
                        activeRun.current_stage === 'fallback_unblock') && (
                        <div className="qa-pill-row">
                          <span style={{ fontSize: 11.5, color: 'var(--text-muted)', fontWeight: 600 }}>
                            {isFallbackActive ? 'Frontier checks' : 'Local checks'}
                          </span>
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
                                  <Loader2 size={11} className="spin" />
                                ) : cmd.status === 'failed' ? (
                                  <XCircle size={11} />
                                ) : hasHygiene ? (
                                  <AlertTriangle size={11} />
                                ) : (
                                  <CheckCircle2 size={11} />
                                )}
                                <span>{cmd.name}</span>
                                {cmd.duration_seconds !== null && (
                                  <span>{cmd.duration_seconds.toFixed(1)}s</span>
                                )}
                                {slowCount > 0 && (
                                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: 2 }}>
                                    <Clock size={10} />
                                    {slowCount}
                                  </span>
                                )}
                                {warnCount > 0 && slowCount === 0 && <span>· {warnCount} warn</span>}
                              </span>
                            )
                          })}
                        </div>
                      )}

                    {/* Live test checks */}
                    {qaCommands.length > 0 && (
                      <div className="qa-pill-row">
                        <span style={{ fontSize: 11.5, color: 'var(--text-muted)', fontWeight: 600 }}>
                          Test checks
                        </span>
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
                                <Loader2 size={11} className="spin" />
                              ) : cmd.status === 'failed' ? (
                                <XCircle size={11} />
                              ) : hasHygiene ? (
                                <AlertTriangle size={11} />
                              ) : (
                                <CheckCircle2 size={11} />
                              )}
                              <span>{cmd.name}</span>
                              {cmd.duration_seconds !== null && (
                                <span>{cmd.duration_seconds.toFixed(1)}s</span>
                              )}
                              {slowCount > 0 && (
                                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 2 }}>
                                  <Clock size={10} />
                                  {slowCount}
                                </span>
                              )}
                              {warnCount > 0 && slowCount === 0 && <span>· {warnCount} warn</span>}
                            </span>
                          )
                        })}
                      </div>
                    )}

                    {/* Live deterministic integrity guard */}
                    {integrityGuard && (
                      <div style={{ marginTop: 8 }}>
                        <div className="qa-pill-row" style={{ marginTop: 0 }}>
                          <span style={{ fontSize: 11.5, color: 'var(--text-muted)', fontWeight: 600 }}>
                            Integrity guard
                          </span>
                          <span
                            className={`badge badge-${integrityGuard.passed ? 'emerald' : 'crimson'} mono`}
                            title={integrityGuard.summary}
                          >
                            {integrityGuard.passed ? (
                              <CheckCircle2 size={11} />
                            ) : (
                              <ShieldAlert size={11} />
                            )}
                            <span>
                              {integrityGuard.passed
                                ? 'Conformance & stubs clean'
                                : `${integrityGuard.violations.length} violation(s)`}
                            </span>
                          </span>
                        </div>
                        {!integrityGuard.passed && integrityGuard.violations.length > 0 && (
                          <div className="issue-reason blocker" style={{ marginTop: 6, fontSize: 12 }}>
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

                    {/* Live reviewer routing pills */}
                    {routing && routing.reviewers.length > 0 && (
                      <div className="qa-pill-row">
                        <span style={{ fontSize: 11.5, color: 'var(--text-muted)', fontWeight: 600 }}>
                          Reviewers
                        </span>
                        {routing.reviewers.map((r) => {
                          const completed = activeRun.stages.find((s) => s.role === r)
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
                              {isActive && <Loader2 size={11} className="spin" />}
                              {formatRoleName(r)}
                              {completed ? ` · ${completed.decision}` : ''}
                            </span>
                          )
                        })}
                        {routing.adversarial_security_required && (() => {
                          const advDone = activeRun.stages.find(
                            (s) => s.role === 'adversarial_security',
                          )
                          const advActive = activeRun.current_stage === 'adversarial_security'
                          return (
                            <span
                              className={`badge badge-${
                                advDone
                                  ? statusTone(advDone.decision)
                                  : advActive
                                    ? 'ochre'
                                    : 'cobalt'
                              }`}
                              title={(routing.adversarial_security_reasons || []).join('; ')}
                            >
                              {advActive ? (
                                <Loader2 size={11} className="spin" />
                              ) : (
                                <Sparkles size={11} />
                              )}
                              Security audit (Frontier)
                              {advDone ? ` · ${advDone.decision}` : ''}
                            </span>
                          )
                        })()}
                        {routing.protected_paths_hit.length > 0 && (
                          <span className="badge badge-amber">
                            <ShieldAlert size={11} />
                            Protected path
                          </span>
                        )}
                      </div>
                    )}
                  </div>
                )}

                {/* Concise Plain-English status (verbose rationale collapsed by default) */}
                {activeRun &&
                  (() => {
                    const briefing = buildActiveRunBriefing(activeRun)
                    const hasWhy = briefing.whyLines.length > 0
                    return (
                      <div
                        className={`plain-status-brief is-compact tone-${briefing.tone}`}
                        id="live-plain-briefing"
                        role="status"
                      >
                        <div className="plain-status-brief-head">
                          <span className="plain-status-brief-kicker">Status</span>
                          <strong style={{ flex: '1 1 200px' }}>{briefing.headline}</strong>
                          {isFallbackActive && activeRun.active_model && (
                            <span className="badge badge-amber mono">{activeRun.active_model}</span>
                          )}
                          {hasWhy && (
                            <button
                              type="button"
                              className="monitor-inline-toggle"
                              onClick={() => setBriefingExpanded((v) => !v)}
                              aria-expanded={briefingExpanded}
                            >
                              <span>
                                {briefingExpanded ? 'Hide why' : `Why (${briefing.whyLines.length})`}
                              </span>
                              {briefingExpanded ? (
                                <ChevronDown size={13} />
                              ) : (
                                <ChevronRight size={13} />
                              )}
                            </button>
                          )}
                        </div>
                        {briefingExpanded && hasWhy && (
                          <ul className="plain-status-brief-why">
                            {briefing.whyLines.map((line, i) => (
                              <li key={i}>{line}</li>
                            ))}
                          </ul>
                        )}
                      </div>
                    )
                  })()}

                {/* Outcome & next step (last completed run when idle) */}
                {!activeRun &&
                  runtime.last_run &&
                  (() => {
                    const outcome = buildRunOutcomeBriefing(runtime.last_run)
                    const isLongDetail = Boolean(
                      outcome.detail &&
                        (outcome.detail.length > 160 || outcome.detail.includes('\n')),
                    )
                    return (
                      <div
                        className={`plain-status-brief is-compact tone-${outcome.tone}`}
                        id="last-run-plain-briefing"
                        role="status"
                      >
                        <div className="plain-status-brief-head">
                          <span className="plain-status-brief-kicker">Outcome</span>
                          <strong style={{ flex: '1 1 200px' }}>{outcome.headline}</strong>
                          {isLongDetail && (
                            <button
                              type="button"
                              className="monitor-inline-toggle"
                              onClick={() => setBriefingExpanded((v) => !v)}
                              aria-expanded={briefingExpanded}
                            >
                              <span>{briefingExpanded ? 'Hide details' : 'Details'}</span>
                              {briefingExpanded ? (
                                <ChevronDown size={13} />
                              ) : (
                                <ChevronRight size={13} />
                              )}
                            </button>
                          )}
                        </div>
                        {outcome.detail && (!isLongDetail || briefingExpanded) && (
                          <p className="plain-status-brief-detail">{outcome.detail}</p>
                        )}
                        {outcome.nextStep && (
                          <p className="plain-status-brief-next">
                            <span>Next:</span> {outcome.nextStep}
                          </p>
                        )}
                      </div>
                    )
                  })()}

                {/* Plain-English "Why this rework is running" context card */}
                {activeRun && activeRun.is_rework && activeRun.rework_reason_summary && (
                  <div className="rework-event-card" id="rework-context-card">
                    <button
                      type="button"
                      className="rework-event-toggle"
                      disabled={!activeRun.rework_reason_detail}
                      onClick={() => setReworkContextExpanded((v) => !v)}
                      aria-expanded={reworkContextExpanded}
                    >
                      <AlertTriangle size={14} style={{ flexShrink: 0 }} />
                      <strong className="rework-event-tag">
                        Rework context
                        {activeRun.existing_pr_number ? ` (PR #${activeRun.existing_pr_number})` : ''}
                      </strong>
                      <span className="rework-event-summary">{activeRun.rework_reason_summary}</span>
                      {activeRun.rework_reason_detail && (
                        <span className="rework-event-chevron">
                          <span>{reworkContextExpanded ? 'Hide' : 'What’s requested'}</span>
                          {reworkContextExpanded ? (
                            <ChevronDown size={13} />
                          ) : (
                            <ChevronRight size={13} />
                          )}
                        </span>
                      )}
                    </button>
                    {reworkContextExpanded && activeRun.rework_reason_detail && (
                      <pre className="rework-event-details mono">{activeRun.rework_reason_detail}</pre>
                    )}
                  </div>
                )}

                {/* Live Rework Loop Events */}
                {activeRun && activeRun.rework_events.length > 0 && (
                  <div className="rework-event-list" style={{ marginBottom: 0 }}>
                    {activeRun.rework_events.map((rw, idx) => {
                      const summaryText = summarizeReworkEvent(rw)
                      const detailText = (rw.feedback || '').trim()
                      const hasMoreDetail = detailText.length > 0 && detailText !== summaryText
                      const isOpen = !!expandedReworkIdx[idx]
                      return (
                        <div key={idx} className="rework-event-card">
                          <button
                            type="button"
                            className="rework-event-toggle"
                            disabled={!hasMoreDetail}
                            onClick={() =>
                              setExpandedReworkIdx((prev) => ({ ...prev, [idx]: !prev[idx] }))
                            }
                            aria-expanded={isOpen}
                          >
                            <RotateCcw size={13} style={{ flexShrink: 0 }} />
                            <strong className="rework-event-tag">
                              {rw.is_dev_retry
                                ? `Build retry #${rw.dev_retry_cycles || idx + 1}`
                                : `Rework #${rw.rework_cycles} · ${formatRoleName(rw.rejecting_gate)}`}
                            </strong>
                            <span className="rework-event-summary">{summaryText}</span>
                            {hasMoreDetail && (
                              <span className="rework-event-chevron">
                                <span>{isOpen ? 'Hide' : 'Details'}</span>
                                {isOpen ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                              </span>
                            )}
                          </button>
                          {isOpen && hasMoreDetail && (
                            <pre className="rework-event-details mono">{detailText}</pre>
                          )}
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>

              {/* Right: Resource budgets, live throughput gauge, and local/frontier split */}
              <div className="monitor-hero-metrics">
                {renderBudgetMeters(true)}

                {hasThroughput && (
                  <ThroughputGauge
                    live={activeRun?.throughput}
                    completed={runtime.last_run?.throughput}
                    isActive={Boolean(activeRun)}
                    issueNumber={activeRun?.issue_number ?? runtime.last_run?.issue_number}
                    modelName={activeRun?.active_model}
                    compact
                  />
                )}

                {hasProvenance && liveProvenance && (
                  <div className="live-provenance-row is-compact" id="live-provenance-split">
                    <div className="live-provenance-head">
                      <span style={{ fontWeight: 600, fontSize: 12 }}>
                        Local vs. Frontier
                      </span>
                      <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-secondary)' }}>
                        Local {liveProvenance.local_calls} ({formatTokens(liveProvenance.local_uncached_tokens)}) · Frontier{' '}
                        {liveProvenance.frontier_calls} ({formatTokens(liveProvenance.frontier_uncached_tokens)})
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
            </div>
          ) : (
            renderBudgetMeters(false)
          )}
        </div>
      </div>

      {/* Compact Server & GPU Telemetry Gauge Bar (click any gauge or Details for full overlay) */}
      <ServerTelemetryGaugeBar
        stats={systemStats}
        connected={connected}
        onRefresh={onRefreshSystemStats}
        refreshing={refreshingSystemStats}
      />

      {/* Compact Live Pulse (latest 4 activity items or log lines, click to open side drawer) */}
      <div className="panel monitor-pulse-panel">
        <div className="panel-header monitor-pulse-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            {previewActivities.length > 0 ? (
              <>
                <Activity size={14} color="var(--tone-cobalt-fg)" />
                <h2 className="panel-title">Recent activity</h2>
                <span className="tab-count">{recentActivities.length}</span>
              </>
            ) : (
              <>
                <Terminal size={14} />
                <h2 className="panel-title">Recent logs</h2>
                <span className="tab-count">{runtime.recent_logs.length}</span>
              </>
            )}
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            {recentActivities.length > 0 && (
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => setStreamDrawerTab('activity')}
              >
                <span>All activity ({recentActivities.length})</span>
                <ChevronRight size={13} />
              </button>
            )}
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => setStreamDrawerTab('logs')}
            >
              <span>Logs ({runtime.recent_logs.length})</span>
              <ChevronRight size={13} />
            </button>
          </div>
        </div>
        <div className="panel-body monitor-pulse-body">
          {previewActivities.length > 0 ? (
            <div className="monitor-pulse-list">
              {previewActivities.map((item, idx) => (
                <button
                  key={idx}
                  type="button"
                  className="activity-row is-clickable"
                  onClick={() => setStreamDrawerTab('activity')}
                  title="Open full activity stream"
                >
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
                </button>
              ))}
            </div>
          ) : previewLogs.length > 0 ? (
            <button
              type="button"
              className="monitor-pulse-logs"
              onClick={() => setStreamDrawerTab('logs')}
              title="Open full logs drawer"
            >
              {previewLogs.map((entry, idx) => (
                <div key={idx} className="log-line">
                  <span className="log-time">{formatTimeShort(entry.timestamp)}</span>
                  <span className={`log-level ${entry.level}`}>{entry.level}</span>
                  <span className="log-msg">{entry.message}</span>
                </div>
              ))}
            </button>
          ) : (
            <div className="monitor-pulse-empty">
              No live activity or logs yet. Use <strong>Run next</strong> in the top bar or launch an
              issue from the Board.
            </div>
          )}
        </div>
      </div>

      {/* Right-Side Slide-Over Drawer for full Activity & Logs streams */}
      {streamDrawerTab && (
        <div
          className="drawer-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label="Live activity and logs"
          onClick={(e) => {
            if (e.target === e.currentTarget) setStreamDrawerTab(null)
          }}
        >
          <div className="drawer-panel monitor-stream-drawer">
            <div className="drawer-header monitor-stream-drawer-header">
              <div className="monitor-stream-tabs" role="tablist" aria-label="Live stream views">
                <button
                  type="button"
                  role="tab"
                  aria-selected={streamDrawerTab === 'activity'}
                  className={`btn btn-sm ${streamDrawerTab === 'activity' ? 'btn-primary' : ''}`}
                  onClick={() => setStreamDrawerTab('activity')}
                >
                  <Activity size={13} />
                  <span>Activity</span>
                  <span className="tab-count">{recentActivities.length}</span>
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={streamDrawerTab === 'logs'}
                  className={`btn btn-sm ${streamDrawerTab === 'logs' ? 'btn-primary' : ''}`}
                  onClick={() => setStreamDrawerTab('logs')}
                >
                  <Terminal size={13} />
                  <span>Logs</span>
                  <span className="tab-count">{runtime.recent_logs.length}</span>
                </button>
              </div>

              <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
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
                  <span style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>Newest first</span>
                )}
                <button
                  type="button"
                  className="btn btn-sm btn-icon btn-ghost"
                  onClick={() => setStreamDrawerTab(null)}
                  aria-label="Close live stream drawer"
                >
                  <X size={15} />
                </button>
              </div>
            </div>

            <div className="drawer-body monitor-stream-drawer-body">
              {streamDrawerTab === 'activity' ? (
                recentActivities.length === 0 ? (
                  <div style={{ color: 'var(--text-muted)', fontSize: 13 }}>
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
              ) : (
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
              )}
            </div>
          </div>
        </div>
      )}
    </section>
  )
})
