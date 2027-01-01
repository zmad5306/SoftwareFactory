import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  FileDiff,
  GitPullRequest,
  ShieldAlert,
  Sparkles,
  Workflow,
  XCircle,
} from 'lucide-react'
import { memo, useEffect, useState } from 'react'
import { api } from '../api'
import {
  buildRunOutcomeBriefing,
  formatDuration,
  formatFrontierPurposeSummary,
  formatProvenanceBadge,
  formatRelativeTime,
  formatRoleName,
  formatStatusLabel,
  formatTierLabel,
  formatTokens,
  formatTps,
  formatUsd,
  statusTone,
  tierTone,
  uncachedTokens,
} from '../format'
import type {
  IssueThroughput,
  ProvenanceSummary,
  RoleEventArtifact,
  RunDetailPayload,
  RunSummary,
  SlowTestEntry,
} from '../types'
import { EdgeDock, type EdgeDockTab } from './EdgeDock'
import { HumanText } from './HumanText'
import { IssueLifecycleDiagram } from './IssueLifecycleDiagram'
import { RouterBadge } from './RouterBadge'
import { SandboxBackendBadge, UIVerificationPanel } from './UIVerificationPanel'

interface RunHistoryViewProps {
  runs: RunSummary[]
  provenanceSummary?: ProvenanceSummary | null
  throughputSummary?: IssueThroughput | null
  initialRunId: string | null
  initialEventId?: number | null
  runScope: 'repo' | 'all'
  activeRepo: string
  onRunScopeChange: (scope: 'repo' | 'all') => void
  onSelectIssue: (issueNumber: number) => void
  onSelectRun?: (runId: string, eventId?: number | null) => void
}

type InspectorTab = 'timeline' | 'qa' | 'reviews'
type HistoryDockTab = 'diff' | 'lifecycle' | 'mix'

function deriveProvenanceSummary(runs: RunSummary[]): ProvenanceSummary {
  let localOnlyRuns = 0
  let frontierPlannedRuns = 0
  let fallbackUnblockedRuns = 0
  let adversarialSecurityRuns = 0
  let frontierMergedRuns = 0
  let frontierRescopedRuns = 0
  let localCalls = 0
  let frontierCalls = 0
  let planCalls = 0
  let fallbackCalls = 0
  let advSecCalls = 0
  let mergeCalls = 0
  let rescopeCalls = 0
  let localUncached = 0
  let frontierUncached = 0

  for (const r of runs) {
    const p = r.provenance
    if (!p) {
      localOnlyRuns += 1
      localUncached += uncachedTokens(r.usage)
      continue
    }
    if (p.badge === 'local_only') localOnlyRuns += 1
    if (p.used_frontier_plan) frontierPlannedRuns += 1
    if (p.used_fallback_unblock) fallbackUnblockedRuns += 1
    if (p.used_adversarial_security) adversarialSecurityRuns += 1
    if (p.used_frontier_merge) frontierMergedRuns += 1
    if (p.used_frontier_rescope) frontierRescopedRuns += 1
    localCalls += p.local_calls
    frontierCalls += p.frontier_calls
    planCalls += p.frontier_calls_by_purpose?.plan ?? 0
    fallbackCalls += p.frontier_calls_by_purpose?.fallback_unblock ?? 0
    advSecCalls += p.frontier_calls_by_purpose?.adversarial_security ?? 0
    mergeCalls += p.frontier_calls_by_purpose?.merge ?? 0
    rescopeCalls += p.frontier_calls_by_purpose?.rescope ?? 0
    localUncached += p.local_uncached_tokens
    frontierUncached += p.frontier_uncached_tokens
  }

  const totalRuns = runs.length
  const totalUncached = localUncached + frontierUncached
  const totalCalls = localCalls + frontierCalls
  let frontierShare = 0
  let localShare = 0
  if (totalUncached > 0) {
    frontierShare = Math.round((frontierUncached / totalUncached) * 1000) / 10
    localShare = Math.round((100 - frontierShare) * 10) / 10
  } else if (totalCalls > 0) {
    frontierShare = Math.round((frontierCalls / totalCalls) * 1000) / 10
    localShare = Math.round((100 - frontierShare) * 10) / 10
  }

  return {
    total_runs: totalRuns,
    local_only_runs: localOnlyRuns,
    frontier_planned_runs: frontierPlannedRuns,
    fallback_unblocked_runs: fallbackUnblockedRuns,
    adversarial_security_runs: adversarialSecurityRuns,
    frontier_merged_runs: frontierMergedRuns,
    frontier_rescoped_runs: frontierRescopedRuns,
    local_calls: localCalls,
    frontier_calls: frontierCalls,
    frontier_calls_by_purpose: {
      plan: planCalls,
      fallback_unblock: fallbackCalls,
      adversarial_security: advSecCalls,
      merge: mergeCalls,
      rescope: rescopeCalls,
    },
    local_uncached_tokens: localUncached,
    frontier_uncached_tokens: frontierUncached,
    local_share_pct: localShare,
    frontier_share_pct: frontierShare,
    local_only_pct: totalRuns > 0 ? Math.round((localOnlyRuns / totalRuns) * 1000) / 10 : 0,
  }
}

export const RunHistoryView = memo(function RunHistoryView({
  runs,
  provenanceSummary,
  throughputSummary,
  initialRunId,
  initialEventId = null,
  runScope,
  activeRepo,
  onRunScopeChange,
  onSelectIssue,
  onSelectRun,
}: RunHistoryViewProps) {
  const [selectedRunId, setSelectedRunId] = useState<string | null>(
    () => initialRunId || runs[0]?.run_id || null,
  )
  const [pendingEventId, setPendingEventId] = useState<number | null>(() => initialEventId)
  const [statusFilter, setStatusFilter] = useState<string>('ALL')
  const [detail, setDetail] = useState<RunDetailPayload | null>(null)
  const [diffText, setDiffText] = useState<string | null>(null)
  const [activeTab, setActiveTab] = useState<InspectorTab>('timeline')
  const [dockTab, setDockTab] = useState<HistoryDockTab | null>(null)
  const [expandedEventIds, setExpandedEventIds] = useState<Record<number, boolean>>({})
  const [loadedArtifacts, setLoadedArtifacts] = useState<Record<number, RoleEventArtifact>>({})
  const [loadingDetail, setLoadingDetail] = useState(false)
  const [copiedDiff, setCopiedDiff] = useState(false)

  useEffect(() => {
    if (initialRunId) {
      if (runs.length === 0 || runs.some((r) => r.run_id === initialRunId)) {
        setSelectedRunId(initialRunId)
        if (initialEventId != null) {
          setPendingEventId(initialEventId)
          setActiveTab('timeline')
        }
      } else {
        setSelectedRunId(runs[0].run_id)
      }
      return
    }
    if (runs.length === 0) {
      setSelectedRunId(null)
      setDetail(null)
      setDiffText(null)
      return
    }
    setSelectedRunId(runs[0].run_id)
  }, [initialRunId, initialEventId, runs])

  const handleChooseRun = (runId: string, eventId: number | null = null) => {
    setSelectedRunId(runId)
    if (eventId !== null) {
      setActiveTab('timeline')
      setPendingEventId(eventId)
    }
    onSelectRun?.(runId, eventId)
  }

  useEffect(() => {
    if (!selectedRunId) return
    let active = true
    setLoadingDetail(true)
    setDiffText(null)
    setExpandedEventIds({})
    setLoadedArtifacts({})

    api
      .getRunDetail(selectedRunId)
      .then((data) => {
        if (!active) return
        setDetail(data)
        if (data.has_diff) {
          api
            .getRunDiff(selectedRunId)
            .then((txt) => {
              if (active) setDiffText(txt)
            })
            .catch(() => {
              if (active) setDiffText(null)
            })
        }
      })
      .finally(() => {
        if (active) setLoadingDetail(false)
      })

    return () => {
      active = false
    }
  }, [selectedRunId])

  // Auto-expand, load transcript, and scroll to deep-linked eventId once run detail loads.
  useEffect(() => {
    if (pendingEventId == null || !detail || detail.run.run_id !== selectedRunId) return
    const target = detail.events.find((ev) => ev.id === pendingEventId)
    if (!target) {
      setPendingEventId(null)
      return
    }
    const targetId = target.id
    setActiveTab('timeline')
    setExpandedEventIds((prev) => ({ ...prev, [targetId]: true }))
    setPendingEventId(null)
    if (!loadedArtifacts[targetId]) {
      api
        .getRunEvent(selectedRunId, targetId)
        .then((artifact) => {
          setLoadedArtifacts((prev) => ({ ...prev, [targetId]: artifact }))
        })
        .catch(() => {
          // ignore
        })
    }
    window.requestAnimationFrame(() => {
      document
        .getElementById(`run-event-${targetId}`)
        ?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    })
  }, [pendingEventId, detail, selectedRunId, loadedArtifacts])

  const toggleEvent = async (eventId: number) => {
    const nextOpen = !expandedEventIds[eventId]
    setExpandedEventIds((prev) => ({ ...prev, [eventId]: nextOpen }))
    if (nextOpen && selectedRunId && !loadedArtifacts[eventId]) {
      try {
        const artifact = await api.getRunEvent(selectedRunId, eventId)
        setLoadedArtifacts((prev) => ({ ...prev, [eventId]: artifact }))
      } catch {
        // ignore
      }
    }
  }

  const filteredRuns = runs.filter(
    (r) =>
      statusFilter === 'ALL' ||
      r.final_status === statusFilter ||
      (statusFilter === 'status:ready-for-merge' && r.final_status === 'status:ready-for-uat'),
  )

  const summary = provenanceSummary ?? deriveProvenanceSummary(runs)
  const detailProvenance = detail?.provenance ?? detail?.run.provenance ?? null

  const qaEvents = (detail?.events || []).filter((e) =>
    ['test', 'qa_tester', 'qa_gate'].includes(e.effective_role || e.role),
  )
  const qaHygieneSummary = qaEvents.reduce(
    (acc, ev) => {
      const cmdEvs =
        (
          ev.structured_output as {
            command_evidence?: { hygiene_warnings?: string[]; slow_tests?: SlowTestEntry[] }[]
          }
        )?.command_evidence || []
      for (const cmd of cmdEvs) {
        acc.warnings += cmd.hygiene_warnings?.length || 0
        acc.slowTests += cmd.slow_tests?.length || 0
      }
      return acc
    },
    { warnings: 0, slowTests: 0 },
  )
  const reviewerEvents = (detail?.events || []).filter((e) =>
    [
      'code_review',
      'security_review',
      'adversarial_security',
      'adversarial_security_review',
      'ux_ui_review',
      'code_reviewer',
      'security_reviewer',
      'ux_ui_reviewer',
    ].includes(e.effective_role || e.role),
  )
  const uatEvents = (detail?.events || []).filter((e) =>
    ['accept', 'internal_uat'].includes(e.effective_role || e.role),
  )

  const copyDiff = async () => {
    if (!diffText) return
    try {
      await navigator.clipboard.writeText(diffText)
      setCopiedDiff(true)
      setTimeout(() => setCopiedDiff(false), 1600)
    } catch {
      // ignore clipboard errors
    }
  }

  return (
    <section aria-label="Run history" className="cockpit-shell cockpit-viewport-shell">
      <div className="cockpit-cluster cockpit-viewport-frame">
        {/* Band 1: Unified Header, Compact Provenance Readout & Scope/Status Filters */}
        <div className="cockpit-annunciator-bar">
          <div className="cockpit-header-primary">
            <div className="cockpit-header-id">
              <h1 className="monitor-run-title">Run history</h1>
              {summary.total_runs > 0 && (
                <div
                  className="cockpit-board-kpis mono"
                  id="provenance-summary-strip"
                  aria-label="Local vs frontier audit summary"
                >
                  <span className="cockpit-kpi-pill">
                    <strong>{summary.total_runs}</strong> runs
                  </span>
                  <span className="cockpit-kpi-pill tone-emerald">
                    <strong>{summary.local_share_pct.toFixed(0)}%</strong> local
                  </span>
                  <span className="cockpit-kpi-pill">
                    L:{formatTokens(summary.local_uncached_tokens)} · F:
                    {formatTokens(summary.frontier_uncached_tokens)}
                  </span>
                  {throughputSummary &&
                    (throughputSummary.avg_tokens_per_second > 0 ||
                      throughputSummary.max_tokens_per_second > 0) && (
                      <span className="cockpit-kpi-pill tone-teal">
                        {formatTps(throughputSummary.avg_tokens_per_second)}/
                        {formatTps(throughputSummary.max_tokens_per_second)} t/s
                      </span>
                    )}
                </div>
              )}
            </div>

            <div className="toolbar-group" style={{ gap: 6, flexWrap: 'wrap' }}>
              <button
                id="btn-scope-repo"
                type="button"
                className={`toggle-chip ${runScope === 'repo' ? 'active' : ''}`}
                onClick={() => onRunScopeChange('repo')}
                title={`Show runs for ${activeRepo}`}
              >
                This repo
              </button>
              <button
                id="btn-scope-all"
                type="button"
                className={`toggle-chip ${runScope === 'all' ? 'active' : ''}`}
                onClick={() => onRunScopeChange('all')}
                title="Show runs across all repositories"
              >
                All repos
              </button>
              <span className="scope-divider" aria-hidden="true" />
              {[
                { key: 'ALL', label: 'All' },
                { key: 'status:ready-for-merge', label: 'Merge' },
                { key: 'status:blocked', label: 'Blocked' },
                { key: 'status:needs-human', label: 'Needs human' },
              ].map((f) => (
                <button
                  key={f.key}
                  type="button"
                  className={`toggle-chip ${statusFilter === f.key ? 'active' : ''}`}
                  onClick={() => setStatusFilter(f.key)}
                >
                  {f.label}
                </button>
              ))}
            </div>
          </div>

          {summary.total_runs > 0 && (
            <div
              className="provenance-bar"
              style={{ height: 3 }}
              role="img"
              aria-label={`${summary.local_share_pct.toFixed(1)}% local tokens, ${summary.frontier_share_pct.toFixed(1)}% frontier tokens`}
            >
              <div
                className="provenance-bar-local"
                style={{ width: `${summary.local_share_pct}%` }}
                title={`Local: ${formatTokens(summary.local_uncached_tokens)} uncached tokens (${summary.local_share_pct.toFixed(1)}%)`}
              />
              {summary.frontier_share_pct > 0 && (
                <div
                  className="provenance-bar-frontier"
                  style={{ width: `${summary.frontier_share_pct}%` }}
                  title={`Frontier: ${formatTokens(summary.frontier_uncached_tokens)} uncached tokens (${summary.frontier_share_pct.toFixed(1)}%)`}
                />
              )}
            </div>
          )}
        </div>

        {/* Band 2: Viewport-Locked Split Workspace (Runs List | Selected Run Inspector) */}
        <div className="cockpit-history-split">
          {/* Left: Independently Scrollable Runs List */}
          <div className="cockpit-history-list-col">
            <div className="cockpit-subbar">
              <span className="cockpit-bay-kicker">
                Runs {runScope === 'all' ? '(all repos)' : ''}
              </span>
              <span className="tab-count">{filteredRuns.length}</span>
            </div>
            <div className="run-list cockpit-history-run-list">
              {filteredRuns.length === 0 ? (
                <div className="col-empty" style={{ margin: 16 }}>
                  {runScope === 'repo'
                    ? `No runs recorded yet for ${activeRepo}.`
                    : 'No runs recorded yet.'}
                </div>
              ) : (
                filteredRuns.map((r) => {
                  const uncachedTok = uncachedTokens(r.usage)
                  const cachePct =
                    r.usage.prompt_tokens > 0
                      ? Math.min(
                          100,
                          Math.round((r.usage.cached_tokens / r.usage.prompt_tokens) * 100),
                        )
                      : 0
                  const provBadge = r.provenance ? formatProvenanceBadge(r.provenance.badge) : null
                  const runAvgTps = r.throughput?.avg_tokens_per_second ?? 0
                  const runMaxTps = r.throughput?.max_tokens_per_second ?? 0
                  return (
                    <div
                      key={r.run_id}
                      id={`run-row-${r.run_id}`}
                      className={`run-row ${selectedRunId === r.run_id ? 'selected' : ''}`}
                      onClick={() => handleChooseRun(r.run_id)}
                    >
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                          <span className="mono" style={{ fontWeight: 700, fontSize: 12.5 }}>
                            #{r.issue_number}
                          </span>
                          {runScope === 'all' && r.target_repo && (
                            <span className="badge badge-slate mono">{r.target_repo}</span>
                          )}
                          {provBadge && (
                            <span
                              className={`badge badge-${provBadge.tone}`}
                              title={provBadge.description}
                            >
                              {r.provenance?.used_fallback_unblock && <Sparkles size={10} />}
                              {provBadge.label}
                            </span>
                          )}
                          <RouterBadge decisions={r.router_decisions} expandable={false} />
                          {r.is_rework && <span className="badge badge-amber">Rework</span>}
                          {r.has_diff && (
                            <FileDiff size={12} color="var(--text-muted)" aria-label="Has diff" />
                          )}
                        </div>
                        <span className={`badge badge-${statusTone(r.final_status)}`}>
                          {formatStatusLabel(r.final_status)}
                        </span>
                      </div>

                      <div
                        style={{
                          fontSize: 12.5,
                          fontWeight: 600,
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                        }}
                      >
                        {r.issue_title}
                      </div>

                      <div
                        className="mono"
                        style={{
                          display: 'flex',
                          justifyContent: 'space-between',
                          fontSize: 11,
                          color: 'var(--text-muted)',
                          gap: 8,
                        }}
                      >
                        <span>
                          {r.provenance && r.provenance.frontier_calls > 0
                            ? `L:${formatTokens(r.provenance.local_uncached_tokens)} · F:${formatTokens(r.provenance.frontier_uncached_tokens)}`
                            : `${formatTokens(uncachedTok)} tok (${cachePct}% cached)`}{' '}
                          · {formatUsd(r.usage.estimated_cost_usd)}
                          {(runAvgTps > 0 || runMaxTps > 0) && (
                            <span
                              style={{ color: 'var(--tone-teal-fg)' }}
                              title={`Avg: ${formatTps(runAvgTps)} tok/s · Max: ${formatTps(runMaxTps)} tok/s`}
                            >
                              {' '}
                              · {formatTps(runAvgTps)}/{formatTps(runMaxTps)} t/s
                            </span>
                          )}
                        </span>
                        <span>{formatRelativeTime(r.started_at)}</span>
                      </div>
                    </div>
                  )
                })
              )}
            </div>
          </div>

          {/* Right: Selected Run Detail */}
          <div className="cockpit-history-detail-col">
            {loadingDetail && (
              <div className="panel-body" style={{ color: 'var(--text-muted)' }}>
                Loading run...
              </div>
            )}

            {!loadingDetail && !detail && (
              <div className="panel-body" style={{ color: 'var(--text-muted)' }}>
                Select a run to view its timeline, test output, reviews, and diff.
              </div>
            )}

            {!loadingDetail && detail && (
              <>
                {/* Crisp 2-Row Run Detail Header (matches Live Monitor grammar) */}
                <div className="cockpit-detail-header">
                  <div className="cockpit-header-primary">
                    <div className="cockpit-header-id">
                      {statusTone(detail.run.final_status) === 'crimson' ? (
                        <XCircle size={15} color="var(--tone-crimson-fg)" style={{ flexShrink: 0 }} />
                      ) : statusTone(detail.run.final_status) === 'amber' ? (
                        <AlertTriangle size={15} color="var(--tone-amber-fg)" style={{ flexShrink: 0 }} />
                      ) : (
                        <CheckCircle2 size={15} color="var(--tone-emerald-fg)" style={{ flexShrink: 0 }} />
                      )}
                      <button
                        type="button"
                        className="cockpit-issue-tag mono"
                        onClick={() => onSelectIssue(detail.run.issue_number)}
                        title={`Open issue #${detail.run.issue_number}`}
                      >
                        #{detail.run.issue_number}
                      </button>
                      <h2 className="monitor-run-title" title={detail.run.issue_title}>
                        {detail.run.issue_title}
                      </h2>
                      <span className={`badge badge-${statusTone(detail.run.final_status)}`}>
                        {formatStatusLabel(detail.run.final_status)}
                      </span>
                    </div>

                    <div className="cockpit-header-actions mono" style={{ fontSize: 11.5, color: 'var(--text-secondary)' }}>
                      <span>
                        {formatTokens(uncachedTokens(detail.run.usage))} ·{' '}
                        {formatUsd(detail.run.usage.estimated_cost_usd)} ·{' '}
                        {formatDuration(detail.run.started_at, detail.run.finished_at)}
                      </span>
                    </div>
                  </div>

                  <div className="cockpit-header-sub">
                    <div className="cockpit-parent-crumb mono" style={{ fontSize: 11 }}>
                      <span>{detail.run.run_id}</span>
                      {detail.run.rework_cycles > 0 && (
                        <span>· {detail.run.rework_cycles} rework</span>
                      )}
                      {detail.run.throughput &&
                        (detail.run.throughput.avg_tokens_per_second > 0 ||
                          detail.run.throughput.max_tokens_per_second > 0) && (
                          <span style={{ color: 'var(--tone-teal-fg)', fontWeight: 600 }}>
                            · {formatTps(detail.run.throughput.avg_tokens_per_second)}/
                            {formatTps(detail.run.throughput.max_tokens_per_second)} t/s
                          </span>
                        )}
                    </div>

                    <div className="cockpit-header-meta">
                      {detail.run.target_repo && (
                        <span className="badge badge-slate mono">{detail.run.target_repo}</span>
                      )}
                      <RouterBadge
                        id="run-detail-router-badge"
                        decisions={detail.router_decisions ?? detail.run.router_decisions}
                      />
                      {detail.run.pr_number && (
                        <span className="badge badge-teal mono">
                          <GitPullRequest size={10} />
                          PR #{detail.run.pr_number}
                        </span>
                      )}
                      <SandboxBackendBadge
                        backend={detail.run.sandbox_backend || 'worktree'}
                        services={detail.run.sandbox_services}
                      />
                      {detailProvenance &&
                        (() => {
                          const b = formatProvenanceBadge(detailProvenance.badge)
                          return (
                            <span className={`badge badge-${b.tone}`} title={b.description}>
                              {detailProvenance.used_fallback_unblock && <Sparkles size={10} />}
                              {b.label}
                            </span>
                          )
                        })()}
                    </div>
                  </div>
                </div>

                {/* Compact Outcome + Provenance Strip */}
                {(() => {
                  const outcome = buildRunOutcomeBriefing(detail.run)
                  return (
                    <div
                      className="cockpit-detail-brief"
                      id="run-history-outcome-brief"
                    >
                      <div className="cockpit-progress-row" style={{ padding: '6px 14px' }}>
                        <div className="cockpit-progress-left">
                          <span className="cockpit-bay-kicker">Outcome</span>
                          <span className="cockpit-exec-sep" aria-hidden="true" />
                          <span className={`cockpit-exec-headline tone-${outcome.tone}`} title={outcome.detail || outcome.headline}>
                            {outcome.headline}
                          </span>
                          {outcome.nextStep && (
                            <span className="cockpit-progress-next" title={outcome.nextStep}>
                              <strong>Next:</strong> {outcome.nextStep}
                            </span>
                          )}
                        </div>
                        {detailProvenance && (
                          <div className="cockpit-progress-right mono" id="run-detail-provenance" style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                            <span>
                              L:{detailProvenance.local_calls} ({detailProvenance.local_share_pct.toFixed(0)}%)
                            </span>
                            {detailProvenance.frontier_calls > 0 && (
                              <span>
                                · F:{detailProvenance.frontier_calls} ({detailProvenance.frontier_share_pct.toFixed(0)}%)
                              </span>
                            )}
                          </div>
                        )}
                      </div>
                      {detail.run.reason && (
                        <div style={{ padding: '0 14px 8px' }}>
                          <HumanText
                            text={detail.run.reason}
                            kind="run_reason"
                            variant="compact"
                            context={`Run ${detail.run.run_id} (${detail.run.final_status})`}
                          />
                        </div>
                      )}
                    </div>
                  )
                })()}

                <div className="inspector-tabs" role="tablist">
                  <button
                    id="tab-run-timeline"
                    type="button"
                    role="tab"
                    aria-selected={activeTab === 'timeline'}
                    className={`inspector-tab ${activeTab === 'timeline' ? 'active' : ''}`}
                    onClick={() => setActiveTab('timeline')}
                  >
                    Timeline ({detail.events.length})
                  </button>
                  <button
                    id="tab-run-qa"
                    type="button"
                    role="tab"
                    aria-selected={activeTab === 'qa'}
                    className={`inspector-tab ${activeTab === 'qa' ? 'active' : ''}`}
                    onClick={() => setActiveTab('qa')}
                    style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}
                  >
                    <span>Test ({qaEvents.length})</span>
                    {(qaHygieneSummary.warnings > 0 || qaHygieneSummary.slowTests > 0) && (
                      <span
                        className="badge badge-amber mono"
                        title={`${qaHygieneSummary.warnings} verification hygiene warning(s), ${qaHygieneSummary.slowTests} slow test(s)`}
                        style={{ padding: '1px 5px', fontSize: 10.5 }}
                      >
                        <AlertTriangle size={10} />
                        {qaHygieneSummary.warnings || qaHygieneSummary.slowTests}
                      </span>
                    )}
                  </button>
                  <button
                    id="tab-run-reviews"
                    type="button"
                    role="tab"
                    aria-selected={activeTab === 'reviews'}
                    className={`inspector-tab ${activeTab === 'reviews' ? 'active' : ''}`}
                    onClick={() => setActiveTab('reviews')}
                  >
                    Review &amp; accept ({reviewerEvents.length + uatEvents.length})
                  </button>
                  <div style={{ marginLeft: 'auto', display: 'flex', alignItems: 'center', gap: 6, paddingRight: 10 }}>
                    {detail.has_diff && (
                      <button
                        type="button"
                        className={`cockpit-pod-action ${dockTab === 'diff' ? 'is-active' : ''}`}
                        onClick={() => setDockTab((prev) => (prev === 'diff' ? null : 'diff'))}
                      >
                        <FileDiff size={11} />
                        <span>Diff</span>
                      </button>
                    )}
                    <button
                      type="button"
                      className={`cockpit-pod-action ${dockTab === 'lifecycle' ? 'is-active' : ''}`}
                      onClick={() =>
                        setDockTab((prev) => (prev === 'lifecycle' ? null : 'lifecycle'))
                      }
                    >
                      <Workflow size={11} />
                      <span>Lifecycle</span>
                    </button>
                  </div>
                </div>

                <div className="panel-body cockpit-history-detail-body">
                  {/* Tab 1: Timeline & Transcripts */}
                {activeTab === 'timeline' && (
                  <div>
                    {detail.events.map((ev) => {
                      const isOpen = Boolean(expandedEventIds[ev.id])
                      const artifact = loadedArtifacts[ev.id]
                      const displayRole = ev.effective_role || ev.role
                      const isFallback = displayRole === 'fallback_unblock'
                      const isFrontier = ev.tier === 'frontier'
                      const evUncached =
                        ev.uncached_tokens ??
                        Math.max(0, ev.prompt_tokens - ev.cached_tokens) + ev.completion_tokens
                      const stepIdx =
                        typeof ev.structured_output?.build_step_index === 'number'
                          ? ev.structured_output.build_step_index
                          : null
                      const stepTotal =
                        typeof ev.structured_output?.build_step_total === 'number'
                          ? ev.structured_output.build_step_total
                          : null
                      const stepTitle =
                        typeof ev.structured_output?.build_step_title === 'string'
                          ? ev.structured_output.build_step_title
                          : ''
                      return (
                        <div
                          key={ev.id}
                          id={`run-event-${ev.id}`}
                          className={`event-accordion ${
                            isFallback
                              ? 'event-fallback'
                              : isFrontier
                                ? 'event-frontier'
                                : ''
                          }`}
                        >
                          <button
                            type="button"
                            className="event-accordion-head"
                            onClick={() => toggleEvent(ev.id)}
                          >
                            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                              {isOpen ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
                              <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                                #{ev.iteration}
                              </span>
                              <span className={`badge badge-${tierTone(ev.tier, displayRole)}`}>
                                {isFallback && <Sparkles size={10} />}
                                {formatTierLabel(ev.tier)}
                              </span>
                              <strong>{formatRoleName(displayRole)}</strong>
                              {stepIdx !== null && stepTotal !== null && (
                                <span
                                  className={`badge badge-${ev.decision === 'completed' ? 'teal' : 'crimson'} mono`}
                                  title={stepTitle || `Build step ${stepIdx}/${stepTotal}`}
                                >
                                  {ev.decision === 'completed' ? '✓' : '✗'} Step {stepIdx}/{stepTotal}
                                  {stepTitle ? `: ${stepTitle}` : ''}
                                </span>
                              )}
                              <span className={`badge badge-${statusTone(ev.decision)}`}>
                                {ev.decision}
                              </span>
                              <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                                {ev.model}
                              </span>
                            </div>

                            <div className="mono" style={{ fontSize: 11.5, color: 'var(--text-secondary)', flexShrink: 0 }}>
                              {formatTokens(evUncached)} tok · {formatUsd(ev.estimated_cost_usd)}
                            </div>
                          </button>

                          {isOpen && (
                            <div className="event-accordion-body">
                              <div>
                                <div className="drawer-section-title">Stage output</div>
                                <HumanText
                                  text={JSON.stringify(ev.structured_output)}
                                  kind="stage_output"
                                  context={`${formatRoleName(displayRole)} stage (${ev.decision})`}
                                  className="human-surface-card"
                                  rawLabel="Show raw JSON"
                                  rawRenderer={() => (
                                    <pre className="code-block" style={{ maxHeight: 240 }}>
                                      {JSON.stringify(ev.structured_output, null, 2)}
                                    </pre>
                                  )}
                                />
                              </div>

                              <div>
                                <div className="drawer-section-title">
                                  Transcript ({ev.transcript_length} messages)
                                </div>
                                {!artifact ? (
                                  <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>
                                    Loading transcript...
                                  </div>
                                ) : artifact.transcript.length === 0 ? (
                                  <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>
                                    Automated check (no model calls).
                                  </div>
                                ) : (
                                  <HumanText
                                    text={JSON.stringify(artifact.transcript)}
                                    kind="transcript"
                                    context={`${formatRoleName(displayRole)} turn (${artifact.transcript.length} messages)`}
                                    className="human-surface-card"
                                    rawLabel={`Show raw transcript (${artifact.transcript.length} msgs)`}
                                    rawRenderer={() => (
                                      <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                                        {artifact.transcript.map((msg, idx) => (
                                          <div
                                            key={idx}
                                            style={{
                                              border: '1px solid var(--border-subtle)',
                                              borderRadius: 'var(--radius-sm)',
                                              padding: '8px 10px',
                                              background: 'var(--bg-subtle)',
                                            }}
                                          >
                                            <div
                                              className="mono"
                                              style={{
                                                fontSize: 11,
                                                fontWeight: 700,
                                                textTransform: 'uppercase',
                                                color: 'var(--text-muted)',
                                                marginBottom: 4,
                                              }}
                                            >
                                              {msg.role || 'message'}
                                            </div>
                                            <div
                                              className="mono"
                                              style={{
                                                fontSize: 12,
                                                whiteSpace: 'pre-wrap',
                                                maxHeight: 240,
                                                overflow: 'auto',
                                              }}
                                            >
                                              {typeof msg.content === 'string'
                                                ? msg.content
                                                : JSON.stringify(msg.content ?? msg, null, 2)}
                                            </div>
                                          </div>
                                        ))}
                                      </div>
                                    )}
                                  />
                                )}
                              </div>
                            </div>
                          )}
                        </div>
                      )
                    })}
                  </div>
                )}

                {/* Tab 2: Test Verification Output */}
                {activeTab === 'qa' && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                    {detail.ui_verification && (
                      <UIVerificationPanel report={detail.ui_verification} />
                    )}
                    {qaEvents.length === 0 && !detail.ui_verification ? (
                      <div className="col-empty">No test runs recorded.</div>
                    ) : (
                      qaEvents.map((ev) => {
                        const out = ev.structured_output as {
                          summary?: string
                          failures?: string[]
                          integrity_report?: {
                            passed: boolean
                            checked_files?: string[]
                            conformance_files_checked?: string[]
                            summary?: string
                            violations?: {
                              kind: string
                              severity?: string
                              file: string
                              line?: number | null
                              message: string
                              snippet?: string
                            }[]
                          } | null
                          command_evidence?: {
                            name: string
                            command: string
                            exit_code: number
                            stdout?: string
                            stderr?: string
                            duration_seconds?: number
                            hygiene_warnings?: string[]
                            slow_tests?: SlowTestEntry[]
                          }[]
                        }
                        const stepWarnings = (out.command_evidence || []).reduce(
                          (n, c) => n + (c.hygiene_warnings?.length || 0),
                          0,
                        )
                        const stepSlowTests = (out.command_evidence || []).reduce(
                          (n, c) => n + (c.slow_tests?.length || 0),
                          0,
                        )
                        const integrity = out.integrity_report
                        return (
                          <div
                            key={ev.id}
                            style={{
                              border: '1px solid var(--border-subtle)',
                              borderRadius: 'var(--radius-sm)',
                              padding: 14,
                            }}
                          >
                            <div
                              style={{
                                display: 'flex',
                                justifyContent: 'space-between',
                                alignItems: 'center',
                                marginBottom: 10,
                                flexWrap: 'wrap',
                                gap: 8,
                              }}
                            >
                              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                                <strong>Step #{ev.iteration} — Test</strong>
                                <span className={`badge badge-${statusTone(ev.decision)}`}>
                                  {ev.decision}
                                </span>
                                {stepWarnings > 0 && (
                                  <span className="badge badge-amber mono">
                                    <AlertTriangle size={11} />
                                    {stepWarnings} hygiene warning{stepWarnings === 1 ? '' : 's'}
                                  </span>
                                )}
                                {stepSlowTests > 0 && (
                                  <span className="badge badge-amber mono">
                                    <Clock size={11} />
                                    {stepSlowTests} slow test{stepSlowTests === 1 ? '' : 's'}
                                  </span>
                                )}
                                {integrity && (
                                  <span
                                    className={`badge badge-${integrity.passed ? 'emerald' : 'crimson'}`}
                                    title={integrity.summary || ''}
                                  >
                                    <ShieldAlert size={11} />
                                    {integrity.passed
                                      ? 'Integrity guard passed'
                                      : `Integrity guard failed (${integrity.violations?.length ?? 0})`}
                                  </span>
                                )}
                                <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                                  {ev.model}
                                </span>
                              </div>
                            </div>

                            {out.summary && (
                              <div style={{ margin: '0 0 10px' }}>
                                <HumanText
                                  text={out.summary}
                                  kind="qa_output"
                                  context={`Test step #${ev.iteration} (${ev.decision})`}
                                />
                              </div>
                            )}

                            {integrity && !integrity.passed && (integrity.violations || []).length > 0 && (
                              <div
                                className="issue-reason blocker"
                                style={{ marginBottom: 12 }}
                                data-testid="qa-integrity-violations"
                              >
                                <div style={{ fontWeight: 700, marginBottom: 6, display: 'flex', alignItems: 'center', gap: 6 }}>
                                  <ShieldAlert size={14} />
                                  <span>
                                    Deterministic Integrity Guard Violations ({integrity.violations!.length})
                                  </span>
                                </div>
                                <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                                  {integrity.violations!.map((v, vIdx) => (
                                    <div key={vIdx} style={{ fontSize: 12.5 }}>
                                      <span className="badge badge-crimson mono" style={{ marginRight: 6 }}>
                                        {v.kind}
                                      </span>
                                      <span className="mono" style={{ fontWeight: 600 }}>
                                        {v.file}
                                        {v.line ? `:${v.line}` : ''}
                                      </span>
                                      <div style={{ marginTop: 2 }}>{v.message}</div>
                                      {v.snippet && (
                                        <pre className="code-block" style={{ marginTop: 4, padding: '4px 8px' }}>
                                          {v.snippet}
                                        </pre>
                                      )}
                                    </div>
                                  ))}
                                </div>
                              </div>
                            )}

                            {(out.command_evidence || []).map((cmd, idx) => {
                              const cmdWarnings = cmd.hygiene_warnings || []
                              const cmdSlow = cmd.slow_tests || []
                              return (
                                <div key={idx} style={{ marginBottom: 10 }}>
                                  <div
                                    style={{
                                      display: 'flex',
                                      justifyContent: 'space-between',
                                      alignItems: 'center',
                                      marginBottom: 4,
                                      fontSize: 12.5,
                                      gap: 8,
                                      flexWrap: 'wrap',
                                    }}
                                  >
                                    <span className="mono">
                                      <strong>{cmd.name}</strong> · {cmd.command}
                                    </span>
                                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                                      {cmdWarnings.length > 0 && (
                                        <span className="badge badge-amber mono">
                                          <AlertTriangle size={11} />
                                          {cmdWarnings.length} warning{cmdWarnings.length === 1 ? '' : 's'}
                                        </span>
                                      )}
                                      {cmdSlow.length > 0 && (
                                        <span className="badge badge-amber mono">
                                          <Clock size={11} />
                                          {cmdSlow.length} slow
                                        </span>
                                      )}
                                      <span
                                        className={`badge badge-${cmd.exit_code === 0 ? 'emerald' : 'crimson'} mono`}
                                      >
                                        exit {cmd.exit_code} · {cmd.duration_seconds ?? 0}s
                                      </span>
                                    </div>
                                  </div>
                                  {(cmdWarnings.length > 0 || cmdSlow.length > 0) && (
                                    <div
                                      className="issue-reason ochre"
                                      style={{ marginBottom: 6, fontSize: 12 }}
                                    >
                                      {cmdWarnings.length > 0 && (
                                        <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
                                          {cmdWarnings.map((w, wIdx) => (
                                            <div key={wIdx} style={{ display: 'flex', alignItems: 'flex-start', gap: 6 }}>
                                              <AlertTriangle size={12} style={{ marginTop: 2, flexShrink: 0 }} />
                                              <span className="mono">{w}</span>
                                            </div>
                                          ))}
                                        </div>
                                      )}
                                      {cmdSlow.length > 0 && (
                                        <div
                                          style={{
                                            display: 'flex',
                                            flexWrap: 'wrap',
                                            gap: 6,
                                            marginTop: cmdWarnings.length > 0 ? 6 : 0,
                                          }}
                                        >
                                          {cmdSlow.map((st, sIdx) => (
                                            <span
                                              key={sIdx}
                                              className="badge badge-amber mono"
                                              title={`Runner: ${st.runner || 'unknown'} · Threshold: ${st.threshold_seconds ?? '?'}s`}
                                            >
                                              <Clock size={10} />
                                              {st.test} · {st.stalled ? `>${st.duration_seconds}s (stalled)` : `${st.duration_seconds}s`}
                                            </span>
                                          ))}
                                        </div>
                                      )}
                                    </div>
                                  )}
                                  {(cmd.stdout || cmd.stderr) && (() => {
                                    const combinedOut = [cmd.stdout, cmd.stderr]
                                      .filter(Boolean)
                                      .join('\n')
                                    return (
                                      <HumanText
                                        text={combinedOut}
                                        kind="qa_output"
                                        context={`${cmd.name} (${cmd.command}, exit ${cmd.exit_code})`}
                                        className="human-surface-card"
                                        rawLabel="Show raw command output"
                                        rawRenderer={() => (
                                          <pre className="code-block" style={{ maxHeight: 260 }}>
                                            {combinedOut}
                                          </pre>
                                        )}
                                      />
                                    )
                                  })()}
                                </div>
                              )
                            })}
                          </div>
                        )
                      })
                    )}
                  </div>
                )}

                {/* Tab 3: Review & Accept */}
                {activeTab === 'reviews' && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                    {reviewerEvents.length === 0 && uatEvents.length === 0 && (
                      <div className="col-empty">
                        Run stopped before Review and Accept.
                      </div>
                    )}

                    {reviewerEvents.map((ev) => {
                      const displayRole = ev.effective_role || ev.role
                      const isSecurity =
                        displayRole === 'security_review' ||
                        displayRole === 'security_reviewer' ||
                        displayRole === 'adversarial_security' ||
                        displayRole === 'adversarial_security_review'
                      const isAdversarial =
                        displayRole === 'adversarial_security' ||
                        displayRole === 'adversarial_security_review'
                      const out = ev.structured_output as {
                        summary?: string
                        findings?: {
                          severity: string
                          file: string
                          line?: number
                          message: string
                          suggestion?: string
                        }[]
                      }
                      const combinedReview = [
                        out.summary || '',
                        ...(out.findings || []).map(
                          (f) =>
                            `[${f.severity}] ${f.file}${f.line ? `:${f.line}` : ''}: ${f.message}${
                              f.suggestion ? ` (Suggestion: ${f.suggestion})` : ''
                            }`,
                        ),
                      ]
                        .filter(Boolean)
                        .join('\n')
                      return (
                        <div
                          key={ev.id}
                          style={{
                            border: '1px solid var(--border-subtle)',
                            borderRadius: 'var(--radius-sm)',
                            padding: 14,
                          }}
                        >
                          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8, flexWrap: 'wrap', gap: 8 }}>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                              {isSecurity && (
                                <ShieldAlert
                                  size={15}
                                  color={isAdversarial ? 'var(--tone-ochre-fg)' : 'var(--tone-amber-fg)'}
                                />
                              )}
                              <strong>{formatRoleName(displayRole)}</strong>
                              <span className={`badge badge-${tierTone(ev.tier, displayRole)}`}>
                                {ev.tier === 'frontier' && <Sparkles size={10} />}
                                {formatTierLabel(ev.tier)}
                              </span>
                              <span className={`badge badge-${statusTone(ev.decision)}`}>
                                {ev.decision}
                              </span>
                              <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                                {ev.model}
                              </span>
                            </div>
                            <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                              {formatTokens(ev.total_tokens)} tok
                            </span>
                          </div>
                          {combinedReview && (
                            <HumanText
                              text={combinedReview}
                              kind="review_findings"
                              context={`${formatRoleName(displayRole)} (${ev.decision})`}
                              rawLabel={
                                (out.findings || []).length > 0
                                  ? `Show raw findings (${out.findings!.length})`
                                  : 'Show raw review'
                              }
                              rawRenderer={() => (
                                <>
                                  {out.summary && (
                                    <p style={{ margin: '0 0 8px', fontSize: 13, color: 'var(--text-secondary)' }}>
                                      {out.summary}
                                    </p>
                                  )}
                                  {(out.findings || []).length > 0 && (
                                    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                                      {out.findings!.map((f, idx) => (
                                        <div key={idx} className="issue-reason">
                                          <div>
                                            <span className={`badge badge-${f.severity === 'critical' ? 'crimson' : f.severity === 'major' ? 'amber' : 'slate'}`}>
                                              {f.severity}
                                            </span>{' '}
                                            <span className="mono" style={{ fontSize: 12 }}>
                                              {f.file}
                                              {f.line ? `:${f.line}` : ''}
                                            </span>
                                          </div>
                                          <div style={{ marginTop: 4 }}>{f.message}</div>
                                          {f.suggestion && (
                                            <div style={{ marginTop: 3, color: 'var(--text-muted)' }}>
                                              Suggestion: {f.suggestion}
                                            </div>
                                          )}
                                        </div>
                                      ))}
                                    </div>
                                  )}
                                </>
                              )}
                            />
                          )}
                        </div>
                      )
                    })}

                    {uatEvents.map((ev) => {
                      const out = ev.structured_output as {
                        summary?: string
                        criteria_results?: { criterion: string; passed: boolean; evidence?: string }[]
                      }
                      const combinedAccept = [
                        out.summary || '',
                        ...(out.criteria_results || []).map(
                          (c) =>
                            `${c.passed ? 'PASS' : 'FAIL'}: ${c.criterion}${
                              c.evidence ? ` — ${c.evidence}` : ''
                            }`,
                        ),
                      ]
                        .filter(Boolean)
                        .join('\n')
                      return (
                        <div
                          key={ev.id}
                          style={{
                            border: '1px solid var(--border-subtle)',
                            borderRadius: 'var(--radius-sm)',
                            padding: 14,
                          }}
                        >
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 8 }}>
                            <strong>Acceptance checks</strong>
                            <span className={`badge badge-${statusTone(ev.decision)}`}>
                              {ev.decision}
                            </span>
                          </div>
                          {combinedAccept && (
                            <HumanText
                              text={combinedAccept}
                              kind="review_findings"
                              context={`Acceptance check (${ev.decision})`}
                              rawLabel={
                                (out.criteria_results || []).length > 0
                                  ? `Show all criteria (${out.criteria_results!.length})`
                                  : 'Show raw details'
                              }
                              rawRenderer={() => (
                                <>
                                  {out.summary && (
                                    <p style={{ margin: '0 0 10px', fontSize: 13, color: 'var(--text-secondary)' }}>
                                      {out.summary}
                                    </p>
                                  )}
                                  <div style={{ display: 'flex', flexDirection: 'column', gap: 7 }}>
                                    {(out.criteria_results || []).map((c, idx) => (
                                      <div
                                        key={idx}
                                        style={{ display: 'flex', alignItems: 'flex-start', gap: 8, fontSize: 13 }}
                                      >
                                        {c.passed ? (
                                          <CheckCircle2
                                            size={15}
                                            color="var(--tone-emerald-fg)"
                                            style={{ marginTop: 2, flexShrink: 0 }}
                                          />
                                        ) : (
                                          <XCircle
                                            size={15}
                                            color="var(--tone-crimson-fg)"
                                            style={{ marginTop: 2, flexShrink: 0 }}
                                          />
                                        )}
                                        <div>
                                          <div style={{ fontWeight: 500 }}>{c.criterion}</div>
                                          {c.evidence && (
                                            <div className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                                              {c.evidence}
                                            </div>
                                          )}
                                        </div>
                                      </div>
                                    ))}
                                  </div>
                                </>
                              )}
                            />
                          )}
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>
            </>
          )}
          </div>
        </div>
      </div>

      {/* Right-Edge Resizable Dock: Diff, Issue Lifecycle, and Local/Frontier Mix */}
      <EdgeDock<HistoryDockTab>
        ariaLabel="Run history side panels"
        storageKey="vf-history-dock-width"
        defaultWidth={640}
        activeTab={dockTab}
        onActiveTabChange={setDockTab}
        tabs={
          [
            {
              id: 'diff',
              buttonId: 'tab-run-diff',
              label: 'Diff',
              panelTitle: detail ? `Diff · #${detail.run.issue_number}` : 'Run Diff',
              icon: <FileDiff size={13} />,
              count: detail?.has_diff ? '●' : null,
              headerRight: diffText ? (
                <button type="button" className="btn btn-sm" onClick={copyDiff}>
                  <Copy size={12} />
                  <span>{copiedDiff ? 'Copied' : 'Copy diff'}</span>
                </button>
              ) : undefined,
              render: () =>
                !detail ? (
                  <div className="cockpit-dock-empty">Select a run to inspect its diff.</div>
                ) : !diffText ? (
                  <div className="cockpit-dock-empty">
                    No diff recorded for this run. Runs that stop before Publish do not produce a
                    diff.
                  </div>
                ) : (
                  <div className="cockpit-dock-scroll">
                    <div className="diff-viewer">
                      {diffText.split('\n').map((line, idx) => {
                        let cls = 'diff-line'
                        if (
                          line.startsWith('diff --git') ||
                          line.startsWith('+++') ||
                          line.startsWith('---')
                        ) {
                          cls += ' file'
                        } else if (line.startsWith('@@')) {
                          cls += ' hunk'
                        } else if (line.startsWith('+')) {
                          cls += ' add'
                        } else if (line.startsWith('-')) {
                          cls += ' del'
                        }
                        return (
                          <div key={idx} className={cls}>
                            {line || ' '}
                          </div>
                        )
                      })}
                    </div>
                  </div>
                ),
            },
            {
              id: 'lifecycle',
              buttonId: 'tab-run-lifecycle',
              label: 'Lifecycle',
              panelTitle: detail ? `Lifecycle · #${detail.run.issue_number}` : 'Issue Lifecycle',
              icon: <Workflow size={13} />,
              count: detail ? `#${detail.run.issue_number}` : null,
              render: () =>
                detail ? (
                  <div className="cockpit-history-pane">
                    <IssueLifecycleDiagram
                      issueNumber={detail.run.issue_number}
                      compact
                      highlightedRunId={detail.run.run_id}
                      onSelectIssue={onSelectIssue}
                      onInspectRun={(runId, eventId) => {
                        handleChooseRun(runId, eventId ?? null)
                      }}
                    />
                  </div>
                ) : (
                  <div className="cockpit-dock-empty">
                    Select a run to inspect its full multi-run issue lifecycle.
                  </div>
                ),
            },
            ...(summary.total_runs > 0
              ? [
                  {
                    id: 'mix' as const,
                    buttonId: 'tab-run-mix',
                    label: 'Mix',
                    panelTitle: 'Local vs. Frontier Audit',
                    icon: <Sparkles size={13} />,
                    count: `${summary.local_share_pct.toFixed(0)}%`,
                    render: () => (
                      <div className="cockpit-dock-scroll" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                        <div className="cockpit-retry-card" style={{ padding: 12 }}>
                          <div className="cockpit-bay-kicker" style={{ marginBottom: 8 }}>
                            Run Provenance ({summary.total_runs} runs)
                          </div>
                          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                            <span className="badge badge-emerald mono">
                              {summary.local_only_runs} local only ({summary.local_only_pct.toFixed(0)}%)
                            </span>
                            {(summary.frontier_planned_runs ?? 0) > 0 && (
                              <span className="badge badge-teal mono">
                                <Sparkles size={10} />
                                {summary.frontier_planned_runs} frontier plan
                              </span>
                            )}
                            {summary.fallback_unblocked_runs > 0 && (
                              <span className="badge badge-amber mono">
                                <Sparkles size={10} />
                                {summary.fallback_unblocked_runs} assisted
                              </span>
                            )}
                            {(summary.adversarial_security_runs ?? 0) > 0 && (
                              <span className="badge badge-ochre mono">
                                <ShieldAlert size={10} />
                                {summary.adversarial_security_runs} security audit
                              </span>
                            )}
                            {summary.frontier_merged_runs > 0 && (
                              <span className="badge badge-cobalt mono">
                                {summary.frontier_merged_runs} frontier merged
                              </span>
                            )}
                            {(summary.frontier_rescoped_runs ?? 0) > 0 && (
                              <span className="badge badge-teal mono">
                                {summary.frontier_rescoped_runs} broken down
                              </span>
                            )}
                          </div>
                        </div>

                        <div className="cockpit-retry-card" style={{ padding: 12 }}>
                          <div className="cockpit-bay-kicker" style={{ marginBottom: 6 }}>
                            Model Calls &amp; Uncached Tokens
                          </div>
                          <div className="mono" style={{ fontSize: 12.5, color: 'var(--text-primary)', marginBottom: 4 }}>
                            Calls: {summary.local_calls} local / {summary.frontier_calls} frontier
                          </div>
                          {summary.frontier_calls > 0 &&
                            (() => {
                              const breakdown = formatFrontierPurposeSummary(
                                summary.frontier_calls_by_purpose,
                              )
                              return breakdown ? (
                                <div className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)', marginBottom: 6 }}>
                                  Frontier purposes: {breakdown}
                                </div>
                              ) : null
                            })()}
                          <div className="mono" style={{ fontSize: 12.5, color: 'var(--text-primary)', marginBottom: 8 }}>
                            Tokens: {formatTokens(summary.local_uncached_tokens)} local ({summary.local_share_pct.toFixed(1)}%) ·{' '}
                            {formatTokens(summary.frontier_uncached_tokens)} frontier ({summary.frontier_share_pct.toFixed(1)}%)
                          </div>
                          <div className="provenance-bar">
                            <div
                              className="provenance-bar-local"
                              style={{ width: `${summary.local_share_pct}%` }}
                            />
                            {summary.frontier_share_pct > 0 && (
                              <div
                                className="provenance-bar-frontier"
                                style={{ width: `${summary.frontier_share_pct}%` }}
                              />
                            )}
                          </div>
                        </div>

                        {detailProvenance && (
                          <div className="cockpit-retry-card" style={{ padding: 12 }}>
                            <div className="cockpit-bay-kicker" style={{ marginBottom: 6 }}>
                              Selected Run Provenance
                            </div>
                            <div className="mono" style={{ fontSize: 12, color: 'var(--text-primary)' }}>
                              Local: {detailProvenance.local_calls} calls ·{' '}
                              {formatTokens(detailProvenance.local_uncached_tokens)} tok (
                              {detailProvenance.local_share_pct.toFixed(1)}%)
                            </div>
                            <div className="mono" style={{ fontSize: 12, color: 'var(--text-primary)', marginTop: 4 }}>
                              Frontier: {detailProvenance.frontier_calls} calls ·{' '}
                              {formatTokens(detailProvenance.frontier_uncached_tokens)} tok (
                              {detailProvenance.frontier_share_pct.toFixed(1)}%)
                            </div>
                            {detailProvenance.frontier_models.length > 0 && (
                              <div className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)', marginTop: 4 }}>
                                Models: {detailProvenance.frontier_models.join(', ')}
                              </div>
                            )}
                          </div>
                        )}
                      </div>
                    ),
                  },
                ]
              : []),
          ] satisfies EdgeDockTab<HistoryDockTab>[]
        }
      />
    </section>
  )
})
