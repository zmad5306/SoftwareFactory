import {
  CheckCircle2,
  Loader2,
  Play,
  Radio,
  RotateCcw,
  Square,
  Terminal,
} from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import {
  PIPELINE_STAGES,
  formatDuration,
  formatRoleName,
  formatStatusLabel,
  formatTimeShort,
  formatTokens,
  formatUsd,
  normalizeStageKey,
  statusTone,
} from '../format'
import type { BoardPayload, OverviewPayload, RuntimeState } from '../types'

interface LiveMonitorViewProps {
  overview: OverviewPayload
  board: BoardPayload
  runtime: RuntimeState
  selectedProfile: string
  onRunNext: () => void
  onRunIssue: (issueNumber: number, forceRework: boolean) => void
  onStartDaemon: (intervalSeconds: number) => void
  onStopDaemon: () => void
  onInspectRun: (runId: string) => void
}

export function LiveMonitorView({
  overview,
  board,
  runtime,
  selectedProfile,
  onRunNext,
  onRunIssue,
  onStartDaemon,
  onStopDaemon,
  onInspectRun,
}: LiveMonitorViewProps) {
  const openIssues = board.issues.filter((i) => i.state === 'open')
  const [targetIssue, setTargetIssue] = useState<number>(
    () => board.queue_order[0] ?? openIssues[0]?.number ?? 0,
  )
  const [forceRework, setForceRework] = useState(false)
  const [pollInterval, setPollInterval] = useState<number>(overview.poll_interval_seconds)
  const [autoScroll, setAutoScroll] = useState(true)
  const logRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    if (autoScroll && logRef.current) {
      logRef.current.scrollTop = logRef.current.scrollHeight
    }
  }, [runtime.recent_logs.length, autoScroll])

  const activeRun = runtime.active_run
  const isBusy = runtime.worker_state === 'running'

  const activeTokens = activeRun
    ? (activeRun.usage?.prompt_tokens ?? 0) + (activeRun.usage?.completion_tokens ?? 0)
    : runtime.last_run
      ? runtime.last_run.usage.prompt_tokens + runtime.last_run.usage.completion_tokens
      : 0
  const maxTokens = activeRun?.max_tokens ?? overview.guardrails.max_tokens_per_issue
  const tokenPct = Math.min(100, Math.round((activeTokens / Math.max(1, maxTokens)) * 100))

  const activeCost = activeRun
    ? activeRun.usage?.estimated_cost_usd ?? 0
    : runtime.last_run?.usage.estimated_cost_usd ?? 0
  const maxCost = activeRun?.max_cost_usd ?? overview.guardrails.max_cost_usd_per_issue
  const costPct = Math.min(100, Math.round((activeCost / Math.max(0.0001, maxCost)) * 100))

  const activeRework = activeRun ? activeRun.rework_cycles : runtime.last_run?.rework_cycles ?? 0
  const maxRework = activeRun?.max_rework_cycles ?? overview.guardrails.max_rework_cycles
  const reworkPct = Math.min(100, Math.round((activeRework / Math.max(1, maxRework)) * 100))

  const currentStageKey = activeRun ? normalizeStageKey(activeRun.current_stage) : ''
  const completedStages = new Map<string, string>()
  if (activeRun) {
    for (const s of activeRun.stages) {
      completedStages.set(normalizeStageKey(s.stage || s.role), s.decision)
    }
  }

  return (
    <section aria-label="Live Pipeline Monitor">
      <div className="page-header">
        <div>
          <h1 className="page-title">Live Pipeline Monitor</h1>
          <p className="page-subtitle">
            Watch the 6-role LangGraph execution, Pre-Review QA short-circuits, conditional
            specialists, and budget guardrails in real time.
          </p>
        </div>
      </div>

      <div className="monitor-grid">
        {/* Left: Pipeline Stepper, Budget Gauges, Stage Feed, Live Logs */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          <div className="panel">
            <div className="panel-header">
              <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                {isBusy ? (
                  <Loader2 size={16} className="spin" color="var(--tone-cobalt-fg)" />
                ) : (
                  <CheckCircle2 size={16} color="var(--tone-emerald-fg)" />
                )}
                <h2 className="panel-title">
                  {activeRun
                    ? `Running Issue #${activeRun.issue_number}: ${activeRun.issue_title}`
                    : runtime.last_run
                      ? `Last Completed: Issue #${runtime.last_run.issue_number} — ${runtime.last_run.issue_title}`
                      : 'Pipeline Ready — Idle'}
                </h2>
              </div>

              {activeRun ? (
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span className="badge badge-cobalt mono">{activeRun.profile}</span>
                  <span className="mono" style={{ fontSize: 12, color: 'var(--text-muted)' }}>
                    {formatDuration(activeRun.started_at)}
                  </span>
                </div>
              ) : runtime.last_run ? (
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span className={`badge badge-${statusTone(runtime.last_run.final_status)}`}>
                    {formatStatusLabel(runtime.last_run.final_status)}
                  </span>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => onInspectRun(runtime.last_run!.run_id)}
                  >
                    Inspect Artifacts
                  </button>
                </div>
              ) : null}
            </div>

            <div className="panel-body">
              {/* 7-Step Visual Stage Stepper */}
              <div className="stage-stepper">
                {PIPELINE_STAGES.map((stage, idx) => {
                  const isCurrent = Boolean(activeRun && currentStageKey === stage.key)
                  const lastDecision = completedStages.get(stage.key)
                  const isRejected =
                    !isCurrent && (lastDecision === 'fail' || lastDecision === 'reject')
                  const isDone = Boolean(
                    !isCurrent &&
                      ((lastDecision && !isRejected) ||
                        (!activeRun && runtime.last_run?.final_status === 'status:ready-for-uat')),
                  )
                  const isSkipped =
                    stage.key === 'product_owner' && Boolean(activeRun?.is_rework)

                  return (
                    <div
                      key={stage.key}
                      className={`stage-node ${
                        isCurrent ? 'active' : isRejected ? 'rejected' : isDone ? 'done' : ''
                      }`}
                    >
                      <span className="stage-node-index">0{idx + 1}</span>
                      <span className="stage-node-name">{stage.short}</span>
                      <span className="stage-node-status">
                        {isCurrent
                          ? 'running...'
                          : isSkipped
                            ? 'skipped'
                            : lastDecision
                              ? lastDecision
                              : isDone
                                ? 'done'
                                : 'pending'}
                      </span>
                    </div>
                  )
                })}
              </div>

              {/* Guardrails & Budget Gauges */}
              <div className="budget-grid">
                <div className="meter-box">
                  <div className="meter-head">
                    <span>Token Budget</span>
                    <span className="mono">
                      {formatTokens(activeTokens)} / {formatTokens(maxTokens)}
                    </span>
                  </div>
                  <div className="meter-track">
                    <div
                      className={`meter-fill ${
                        tokenPct > 85 ? 'danger' : tokenPct > 65 ? 'warn' : ''
                      }`}
                      style={{ width: `${tokenPct}%` }}
                    />
                  </div>
                </div>

                <div className="meter-box">
                  <div className="meter-head">
                    <span>Estimated Cost</span>
                    <span className="mono">
                      {formatUsd(activeCost)} / {formatUsd(maxCost)}
                    </span>
                  </div>
                  <div className="meter-track">
                    <div
                      className={`meter-fill ${
                        costPct > 85 ? 'danger' : costPct > 65 ? 'warn' : ''
                      }`}
                      style={{ width: `${costPct}%` }}
                    />
                  </div>
                </div>

                <div className="meter-box">
                  <div className="meter-head">
                    <span>Rework Cycles</span>
                    <span className="mono">
                      {activeRework} / {maxRework}
                    </span>
                  </div>
                  <div className="meter-track">
                    <div
                      className={`meter-fill ${
                        activeRework >= maxRework
                          ? 'danger'
                          : activeRework > 0
                            ? 'warn'
                            : ''
                      }`}
                      style={{ width: `${reworkPct}%` }}
                    />
                  </div>
                </div>
              </div>

              {/* Live Rework Loop Events */}
              {activeRun && activeRun.rework_events.length > 0 && (
                <div style={{ marginBottom: 14 }}>
                  {activeRun.rework_events.map((rw, idx) => (
                    <div
                      key={idx}
                      className="issue-reason ochre"
                      style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 6 }}
                    >
                      <RotateCcw size={14} />
                      <span>
                        <strong>Rework Cycle {rw.rework_cycles}</strong> from{' '}
                        <span className="mono">{rw.rejecting_gate}</span>: {rw.feedback}
                      </span>
                    </div>
                  ))}
                </div>
              )}

              {/* Active Stage Event Feed */}
              {activeRun && activeRun.stages.length > 0 && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                  <div className="drawer-section-title">Completed Stages This Run</div>
                  {activeRun.stages.map((st, idx) => (
                    <div
                      key={idx}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 10,
                        padding: '8px 10px',
                        borderRadius: 'var(--radius-sm)',
                        border: '1px solid var(--border-subtle)',
                        background: 'var(--bg-subtle)',
                      }}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
                        <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                          #{st.iteration}
                        </span>
                        <strong style={{ fontSize: 13 }}>{formatRoleName(st.role)}</strong>
                        <span className={`badge badge-${statusTone(st.decision)}`}>
                          {st.decision}
                        </span>
                        {st.summary && (
                          <span
                            style={{
                              fontSize: 12.5,
                              color: 'var(--text-secondary)',
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                              whiteSpace: 'nowrap',
                            }}
                          >
                            {st.summary}
                          </span>
                        )}
                      </div>
                      <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)', flexShrink: 0 }}>
                        {formatTokens(
                          (st.usage?.prompt_tokens ?? 0) + (st.usage?.completion_tokens ?? 0),
                        )}{' '}
                        tok
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>

          {/* Live Log Stream Panel */}
          <div className="panel">
            <div className="panel-header">
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <Terminal size={15} />
                <h2 className="panel-title">Live Execution Log</h2>
                <span className="tab-count">{runtime.recent_logs.length}</span>
              </div>
              <label className="checkbox-row" style={{ fontSize: 12 }}>
                <input
                  type="checkbox"
                  checked={autoScroll}
                  onChange={(e) => setAutoScroll(e.target.checked)}
                />
                <span>Auto-scroll</span>
              </label>
            </div>
            <div className="panel-body" style={{ padding: 12 }}>
              <div className="log-terminal" ref={logRef}>
                {runtime.recent_logs.length === 0 ? (
                  <div style={{ color: '#7b8498' }}>
                    Waiting for factory activity. Click &ldquo;Run Next&rdquo; or launch an issue to
                    stream live pipeline logs.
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
            </div>
          </div>
        </div>

        {/* Right: Execution & Daemon Controls */}
        <aside style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          <div className="panel">
            <div className="panel-header">
              <h2 className="panel-title">Start Work</h2>
              <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                {selectedProfile}
              </span>
            </div>
            <div className="panel-body">
              <button
                id="monitor-btn-run-next"
                type="button"
                className="btn btn-primary"
                style={{ width: '100%', marginBottom: 14 }}
                disabled={isBusy || board.totals.eligible_count === 0}
                onClick={onRunNext}
              >
                <Play size={14} />
                <span>
                  Run Next Eligible
                  {board.queue_order[0] ? ` (#${board.queue_order[0]})` : ''}
                </span>
              </button>

              <div
                style={{
                  borderTop: '1px solid var(--border-subtle)',
                  paddingTop: 14,
                }}
              >
                <div className="form-field">
                  <label className="form-label" htmlFor="monitor-issue-select">
                    Run Specific Issue
                  </label>
                  <select
                    id="monitor-issue-select"
                    className="select"
                    value={targetIssue}
                    onChange={(e) => setTargetIssue(Number(e.target.value))}
                  >
                    {openIssues.map((i) => (
                      <option key={i.number} value={i.number}>
                        #{i.number} [{i.priority}] {i.title.slice(0, 38)}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="form-field">
                  <label className="checkbox-row">
                    <input
                      type="checkbox"
                      checked={forceRework}
                      onChange={(e) => setForceRework(e.target.checked)}
                    />
                    <span>Force rework (enter at Architect)</span>
                  </label>
                </div>

                <button
                  id="monitor-btn-run-specific"
                  type="button"
                  className="btn"
                  style={{ width: '100%' }}
                  disabled={isBusy || !targetIssue}
                  onClick={() => onRunIssue(targetIssue, forceRework)}
                >
                  <Play size={14} />
                  <span>Launch Issue #{targetIssue || '—'}</span>
                </button>
              </div>
            </div>
          </div>

          <div className="panel">
            <div className="panel-header">
              <h2 className="panel-title">Polling Daemon</h2>
              <span
                className={`badge badge-${runtime.daemon.running ? 'emerald' : 'slate'}`}
              >
                {runtime.daemon.running ? 'Running' : 'Stopped'}
              </span>
            </div>
            <div className="panel-body">
              <div className="form-field">
                <label className="form-label" htmlFor="daemon-interval-input">
                  Poll Interval (seconds)
                </label>
                <input
                  id="daemon-interval-input"
                  type="number"
                  min={2}
                  max={600}
                  className="input mono"
                  value={pollInterval}
                  disabled={runtime.daemon.running}
                  onChange={(e) => setPollInterval(Math.max(2, Number(e.target.value) || 10))}
                />
              </div>

              {runtime.daemon.running ? (
                <button
                  type="button"
                  className="btn btn-danger"
                  style={{ width: '100%' }}
                  onClick={onStopDaemon}
                >
                  <Square size={13} />
                  <span>Stop Polling Daemon</span>
                </button>
              ) : (
                <button
                  type="button"
                  className="btn"
                  style={{ width: '100%' }}
                  onClick={() => onStartDaemon(pollInterval)}
                >
                  <Radio size={14} />
                  <span>Start Polling Daemon</span>
                </button>
              )}

              <div
                style={{
                  marginTop: 14,
                  paddingTop: 12,
                  borderTop: '1px solid var(--border-subtle)',
                  display: 'grid',
                  gridTemplateColumns: '1fr 1fr',
                  gap: 8,
                  fontSize: 12,
                }}
              >
                <div>
                  <div style={{ color: 'var(--text-muted)' }}>Polls</div>
                  <div className="mono" style={{ fontWeight: 600 }}>
                    {runtime.daemon.polls}
                  </div>
                </div>
                <div>
                  <div style={{ color: 'var(--text-muted)' }}>Completed</div>
                  <div className="mono" style={{ fontWeight: 600 }}>
                    {runtime.daemon.completed_runs}
                  </div>
                </div>
              </div>
            </div>
          </div>
        </aside>
      </div>
    </section>
  )
}
