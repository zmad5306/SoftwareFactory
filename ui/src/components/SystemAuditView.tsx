import {
  AlertTriangle,
  ArrowUpRight,
  CheckCircle2,
  CheckSquare,
  ChevronDown,
  ChevronRight,
  Clock,
  FileCode2,
  Filter,
  GitCommit,
  Layers,
  Loader2,
  Play,
  RefreshCw,
  Search,
  Send,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Square,
  Terminal,
  X,
  Zap,
} from 'lucide-react'
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api } from '../api'
import { formatRelativeTime } from '../format'
import type {
  ComponentScorecard,
  FactoryHealthReport,
  SystemAuditActivity,
  SystemAuditCategory,
  SystemAuditFinding,
  SystemAuditReport,
  SystemAuditSeverity,
  SystemAuditsListPayload,
} from '../types'

interface SystemAuditViewProps {
  activeRepo: string
  demoMode: boolean
  factoryHealth?: FactoryHealthReport
  liveAuditsById: Record<string, SystemAuditReport>
  liveActivitiesById: Record<string, SystemAuditActivity[]>
  selectedAuditId?: string | null
  onSelectAudit?: (auditId: string | null) => void
  onOpenRefinementSession: (sessionId: string) => void
  onSelectIssue?: (issueNumber: number) => void
  onInspectRun?: (runId: string) => void
  reconnectEpoch?: number
}

const SEVERITY_META: Record<
  SystemAuditSeverity,
  { label: string; badgeClass: string; order: number }
> = {
  critical: { label: 'Critical', badgeClass: 'badge-crimson', order: 0 },
  high: { label: 'High', badgeClass: 'badge-amber', order: 1 },
  medium: { label: 'Medium', badgeClass: 'badge-cobalt', order: 2 },
  low: { label: 'Low', badgeClass: 'badge-slate', order: 3 },
}

const CATEGORY_LABELS: Record<SystemAuditCategory, string> = {
  integration_drift: 'Integration & Wiring',
  conformance_parity: 'Conformance Parity',
  adversarial_security: 'Adversarial Security',
  protocol_reality: 'Protocol Reality',
  test_hygiene: 'Test Hygiene',
  architecture: 'Architecture',
}

const ALL_CATEGORIES: SystemAuditCategory[] = [
  'integration_drift',
  'conformance_parity',
  'adversarial_security',
  'protocol_reality',
  'test_hygiene',
  'architecture',
]

const ALL_SEVERITIES: SystemAuditSeverity[] = ['critical', 'high', 'medium', 'low']

function gradeToneClass(grade: string): string {
  const g = (grade || '').trim().toUpperCase()
  if (g.startsWith('A')) return 'grade-a'
  if (g.startsWith('B')) return 'grade-b'
  if (g.startsWith('C')) return 'grade-c'
  if (g.startsWith('D') || g.startsWith('F')) return 'grade-d'
  return 'grade-na'
}

function countBySeverity(findings: SystemAuditFinding[]): Record<SystemAuditSeverity, number> {
  const counts: Record<SystemAuditSeverity, number> = {
    critical: 0,
    high: 0,
    medium: 0,
    low: 0,
  }
  for (const f of findings) {
    counts[f.severity] = (counts[f.severity] || 0) + 1
  }
  return counts
}

function formatTriggerLabel(trigger: SystemAuditReport['trigger']): string {
  if (trigger === 'periodic') return 'Periodic auto-audit'
  if (trigger === 'epic_complete') return 'Epic completed'
  return 'Manual run'
}

export const SystemAuditView = memo(function SystemAuditView({
  activeRepo,
  demoMode,
  factoryHealth,
  liveAuditsById,
  liveActivitiesById,
  selectedAuditId: routeAuditId = null,
  onSelectAudit,
  onOpenRefinementSession,
  onSelectIssue,
  onInspectRun,
  reconnectEpoch = 0,
}: SystemAuditViewProps) {
  const [listPayload, setListPayload] = useState<SystemAuditsListPayload | null>(null)
  const [audits, setAudits] = useState<SystemAuditReport[]>([])
  const [selectedAuditId, setSelectedAuditId] = useState<string | null>(() => routeAuditId)
  const [fetchedActivities, setFetchedActivities] = useState<Record<string, SystemAuditActivity[]>>(
    {},
  )
  const [loading, setLoading] = useState<boolean>(true)
  const [startingAudit, setStartingAudit] = useState<boolean>(false)
  const [sendingRefinement, setSendingRefinement] = useState<boolean>(false)
  const [autoRemediating, setAutoRemediating] = useState<boolean>(false)
  const [notice, setNotice] = useState<{ kind: 'info' | 'error'; message: string } | null>(null)

  // Optional run options
  const [optionsOpen, setOptionsOpen] = useState<boolean>(false)
  const [runProvider, setRunProvider] = useState<string>('')
  const [runModel, setRunModel] = useState<string>('')
  const [runEffort, setRunEffort] = useState<string>('high')
  const [focusInput, setFocusInput] = useState<string>('')

  // Filtering & selection state
  const [severityFilter, setSeverityFilter] = useState<SystemAuditSeverity | 'all'>('all')
  const [categoryFilter, setCategoryFilter] = useState<SystemAuditCategory | 'all'>('all')
  const [componentFilter, setComponentFilter] = useState<string | null>(null)
  const [searchQuery, setSearchQuery] = useState<string>('')
  const [expandedIds, setExpandedIds] = useState<Set<string>>(() => new Set())
  const [selectedFindingIds, setSelectedFindingIds] = useState<Set<string>>(() => new Set())

  const routeAuditIdRef = useRef<string | null>(routeAuditId)
  useEffect(() => {
    routeAuditIdRef.current = routeAuditId
  }, [routeAuditId])

  const loadAudits = useCallback(async (preserveSelection = true) => {
    try {
      const data = await api.listSystemAudits(50, 'repo')
      setListPayload(data)
      setAudits(data.audits)
      setRunProvider((prev) => prev || data.default_provider)
      setRunModel((prev) => prev || data.default_model)
      setRunEffort((prev) => prev || data.default_effort || 'high')
      setSelectedAuditId((prev) => {
        const requested = routeAuditIdRef.current
        if (requested && data.audits.some((a) => a.audit_id === requested)) {
          return requested
        }
        if (preserveSelection && prev && data.audits.some((a) => a.audit_id === prev)) {
          return prev
        }
        return data.running_audit_id || data.audits[0]?.audit_id || null
      })
    } catch (err) {
      setNotice({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to load holistic system audits',
      })
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    setLoading(true)
    setSelectedAuditId(null)
    setSelectedFindingIds(new Set())
    setComponentFilter(null)
    setRunProvider('')
    setRunModel('')
    void loadAudits(false)
  }, [activeRepo, loadAudits])

  useEffect(() => {
    if (reconnectEpoch > 0) {
      void loadAudits(true)
    }
  }, [reconnectEpoch, loadAudits])

  // Merge live SSE audit updates into local audit list
  const mergedAudits = useMemo(() => {
    const byId = new Map<string, SystemAuditReport>()
    for (const a of audits) {
      byId.set(a.audit_id, a)
    }
    for (const live of Object.values(liveAuditsById)) {
      if (
        live.target_repo &&
        activeRepo &&
        live.target_repo.toLowerCase() !== activeRepo.toLowerCase()
      ) {
        continue
      }
      byId.set(live.audit_id, live)
    }
    return Array.from(byId.values()).sort((a, b) => b.created_at.localeCompare(a.created_at))
  }, [audits, liveAuditsById, activeRepo])

  const effectiveAuditId = onSelectAudit
    ? routeAuditId ?? listPayload?.running_audit_id ?? mergedAudits[0]?.audit_id ?? null
    : selectedAuditId

  const activeAudit = useMemo(() => {
    if (!effectiveAuditId) return mergedAudits[0] ?? null
    return mergedAudits.find((a) => a.audit_id === effectiveAuditId) ?? mergedAudits[0] ?? null
  }, [mergedAudits, effectiveAuditId])

  const runningAudit = useMemo(
    () => mergedAudits.find((a) => a.status === 'running') ?? null,
    [mergedAudits],
  )

  const activeAuditId = activeAudit?.audit_id ?? null
  const activeAuditStatus = activeAudit?.status ?? null

  // Fetch stored activities when selecting a running audit
  useEffect(() => {
    if (!activeAuditId || activeAuditStatus !== 'running') return
    let canceled = false
    void api
      .getSystemAudit(activeAuditId)
      .then((detail) => {
        if (!canceled && detail.activities.length > 0) {
          setFetchedActivities((prev) => ({
            ...prev,
            [activeAuditId]: detail.activities,
          }))
        }
      })
      .catch(() => {})
    return () => {
      canceled = true
    }
  }, [activeAuditId, activeAuditStatus])

  const activeActivities = useMemo(() => {
    if (!activeAudit) return []
    const live = liveActivitiesById[activeAudit.audit_id] ?? []
    const fetched = fetchedActivities[activeAudit.audit_id] ?? []
    if (live.length >= fetched.length) return live
    return fetched
  }, [activeAudit, liveActivitiesById, fetchedActivities])

  const defaultExpandedId = useMemo(() => {
    if (!activeAudit || activeAudit.findings.length === 0) return null
    const firstTop =
      activeAudit.findings.find((f) => f.severity === 'critical' || f.severity === 'high') ??
      activeAudit.findings[0]
    return firstTop?.id ?? null
  }, [activeAudit])

  // Reset finding selection when switching audits
  useEffect(() => {
    setSelectedFindingIds(new Set())
    setComponentFilter(null)
    setExpandedIds(defaultExpandedId ? new Set([defaultExpandedId]) : new Set())
  }, [activeAuditId, defaultExpandedId])

  const severityCounts = useMemo(
    () => countBySeverity(activeAudit?.findings ?? []),
    [activeAudit],
  )

  const criticalHighCount = severityCounts.critical + severityCounts.high

  const filteredFindings = useMemo(() => {
    if (!activeAudit) return []
    const q = searchQuery.trim().toLowerCase()
    return activeAudit.findings.filter((f) => {
      if (severityFilter !== 'all' && f.severity !== severityFilter) return false
      if (categoryFilter !== 'all' && f.category !== categoryFilter) return false
      if (componentFilter && f.component !== componentFilter) return false
      if (q) {
        const hay = [
          f.id,
          f.title,
          f.description,
          f.component,
          f.category,
          ...f.evidence_paths,
          f.recommended_fix,
        ]
          .join(' ')
          .toLowerCase()
        if (!hay.includes(q)) return false
      }
      return true
    })
  }, [activeAudit, severityFilter, categoryFilter, componentFilter, searchQuery])

  const toggleExpand = (id: string) => {
    setExpandedIds((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const toggleSelectFinding = (id: string) => {
    setSelectedFindingIds((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const allVisibleSelected =
    filteredFindings.length > 0 && filteredFindings.every((f) => selectedFindingIds.has(f.id))

  const toggleSelectAllVisible = () => {
    setSelectedFindingIds((prev) => {
      const next = new Set(prev)
      if (allVisibleSelected) {
        for (const f of filteredFindings) next.delete(f.id)
      } else {
        for (const f of filteredFindings) next.add(f.id)
      }
      return next
    })
  }

  const handleRunAudit = async () => {
    setStartingAudit(true)
    setNotice(null)
    try {
      const focusList = focusInput
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean)
      const res = await api.runSystemAudit({
        focus_components: focusList.length > 0 ? focusList : null,
        provider: runProvider || null,
        model: runModel || null,
        effort: runEffort || null,
        async_run: true,
      })
      setAudits((prev) => {
        const filtered = prev.filter((a) => a.audit_id !== res.audit.audit_id)
        return [res.audit, ...filtered]
      })
      setSelectedAuditId(res.audit.audit_id)
      onSelectAudit?.(res.audit.audit_id)
      setNotice({
        kind: 'info',
        message: `Started holistic system audit ${res.audit.audit_id} on ${activeRepo}. Streaming live file inspection...`,
      })
    } catch (err) {
      setNotice({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to start holistic system audit',
      })
    } finally {
      setStartingAudit(false)
    }
  }

  const handleCancelAudit = async (auditId: string) => {
    try {
      await api.cancelSystemAudit(auditId)
      setNotice({ kind: 'info', message: `Requested cancellation for audit ${auditId}.` })
    } catch (err) {
      setNotice({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to cancel audit',
      })
    }
  }

  const handleSendToRefinement = async (findingIds: string[] | 'all_high_critical') => {
    if (!activeAudit) return
    setSendingRefinement(true)
    setNotice(null)
    try {
      const res = await api.sendSystemAuditToRefinement(activeAudit.audit_id, {
        finding_ids: findingIds,
      })
      setAudits((prev) =>
        prev.map((a) => (a.audit_id === res.audit.audit_id ? res.audit : a)),
      )
      setSelectedFindingIds(new Set())
      onOpenRefinementSession(res.session_id)
    } catch (err) {
      setNotice({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to send findings to Refinement Studio',
      })
    } finally {
      setSendingRefinement(false)
    }
  }

  const handleAutoRemediate = async () => {
    if (!activeAudit) return
    setAutoRemediating(true)
    setNotice(null)
    try {
      const res = await api.autoRemediateSystemAudit(activeAudit.audit_id, false)
      setAudits((prev) =>
        prev.map((a) => (a.audit_id === res.audit.audit_id ? res.audit : a)),
      )
      const summary = res.audit.auto_remediation
      const published = summary?.published_issue_numbers ?? []
      const skipped = Object.keys(summary?.skipped_duplicate_open_issues ?? {}).length
      const errs = summary?.errors ?? []
      if (errs.length > 0 && published.length === 0) {
        setNotice({
          kind: 'error',
          message: `Auto-remediation finished with error(s): ${errs[0]}`,
        })
      } else {
        const parts: string[] = []
        if (published.length > 0) {
          parts.push(
            `published ${published.length} issue(s): ${published.map((n) => `#${n}`).join(', ')}`,
          )
        } else {
          parts.push('no new issues published')
        }
        if (skipped > 0) {
          parts.push(`${skipped} skipped as already tracked by open issue(s)`)
        }
        if (errs.length > 0) {
          parts.push(`${errs.length} batch error(s)`)
        }
        setNotice({
          kind: 'info',
          message: `Auto-remediation complete — ${parts.join('; ')}.`,
        })
      }
    } catch (err) {
      setNotice({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Auto-remediation failed',
      })
    } finally {
      setAutoRemediating(false)
    }
  }

  return (
    <div className="audit-view" id="system-audit-view">
      {/* Header Control Bar */}
      <section className="panel audit-hero-panel">
        <div className="panel-body audit-hero-body">
          <div className="audit-hero-main">
            <div className="audit-hero-title-row">
              <div className="audit-hero-icon" aria-hidden="true">
                <ShieldCheck size={20} />
              </div>
              <div>
                <h2 className="audit-hero-title">Holistic System Audit</h2>
                <p className="audit-hero-subtitle">
                  Whole-repository Frontier audit across integration wiring, backend parity,
                  adversarial security, external protocol reality, and test hygiene.
                </p>
              </div>
            </div>

            <div className="audit-hero-meta">
              <span className="badge badge-slate mono">
                {activeRepo}
                {listPayload?.default_branch ? `/${listPayload.default_branch}` : ''}
              </span>
              {activeAudit?.commit_sha && (
                <span className="badge badge-cobalt mono" title="Audited HEAD commit SHA">
                  <GitCommit size={12} />
                  {activeAudit.commit_sha}
                </span>
              )}
              {listPayload && (
                <span className="badge badge-slate mono">
                  {listPayload.merged_prs_since_last_audit} merged PR
                  {listPayload.merged_prs_since_last_audit === 1 ? '' : 's'} since last audit
                </span>
              )}
              {listPayload && listPayload.auto_trigger_every_n_merges > 0 && (
                <span className="badge badge-emerald mono">
                  Auto: every {listPayload.auto_trigger_every_n_merges} merges
                </span>
              )}
              {listPayload?.auto_trigger_on_epic_complete && (
                <span className="badge badge-teal mono">Auto: on Epic complete</span>
              )}
              {listPayload?.auto_remediate_enabled && (
                <span
                  className="badge badge-emerald mono"
                  title={`Auto-remediates ${(listPayload.auto_remediate_severities ?? ['critical', 'high']).join('/')} findings (cap ${listPayload.auto_remediate_max_issues_per_audit ?? 6} issues/audit) via 1-Shot Fast Refine`}
                >
                  <Zap size={11} />
                  Auto-Remediate: {listPayload.auto_remediate_priority_label || 'priority:P0'} →{' '}
                  {listPayload.auto_remediate_queue_label || 'status:ready'}
                </span>
              )}
              {demoMode && <span className="badge badge-amber mono">Demo fixture</span>}
            </div>
          </div>

          <div className="audit-hero-actions">
            {mergedAudits.length > 0 && (
              <select
                id="select-audit-history"
                aria-label="Select audit report"
                className="input audit-history-select mono"
                value={activeAudit?.audit_id ?? ''}
                onChange={(e) => {
                  const nextId = e.target.value || null
                  setSelectedAuditId(nextId)
                  onSelectAudit?.(nextId)
                }}
              >
                {mergedAudits.map((a) => (
                  <option key={a.audit_id} value={a.audit_id}>
                    {a.status === 'running' ? '[RUNNING] ' : `[${a.overall_grade}] `}
                    {a.audit_id} ({a.commit_sha || 'HEAD'})
                  </option>
                ))}
              </select>
            )}

            <button
              type="button"
              className={`btn btn-ghost ${optionsOpen ? 'active' : ''}`}
              onClick={() => setOptionsOpen((v) => !v)}
              title="Configure provider, model, effort, or focus components"
            >
              <SlidersHorizontal size={14} />
              <span>Options</span>
            </button>

            <button
              type="button"
              className="btn btn-icon btn-ghost"
              onClick={() => void loadAudits(true)}
              title="Refresh audits"
              aria-label="Refresh audits"
            >
              <RefreshCw size={14} />
            </button>

            {runningAudit ? (
              <button
                type="button"
                className="btn btn-danger"
                onClick={() => void handleCancelAudit(runningAudit.audit_id)}
              >
                <Square size={13} />
                <span>Cancel Audit</span>
              </button>
            ) : (
              <button
                id="btn-run-holistic-audit"
                type="button"
                className="btn btn-primary"
                onClick={() => void handleRunAudit()}
                disabled={startingAudit}
              >
                {startingAudit ? (
                  <Loader2 size={14} className="spin" />
                ) : (
                  <Play size={14} />
                )}
                <span>Run Holistic Audit</span>
              </button>
            )}
          </div>
        </div>

        {optionsOpen && (
          <div className="audit-options-bar">
            <label className="audit-option-field">
              <span>Provider</span>
              <select
                className="input mono"
                value={runProvider}
                onChange={(e) => {
                  const next = e.target.value
                  setRunProvider(next)
                  const info = listPayload?.providers.find((p) => p.name === next)
                  if (info?.default_model) {
                    setRunModel(info.default_model)
                  }
                }}
              >
                {(listPayload?.providers ?? []).map((p) => (
                  <option key={p.name} value={p.name}>
                    {p.name} {p.available ? '' : '(unavailable)'}
                  </option>
                ))}
                {!listPayload?.providers?.length && <option value={runProvider || 'antigravity'}>{runProvider || 'antigravity'}</option>}
              </select>
            </label>

            <label className="audit-option-field">
              <span>Model</span>
              <input
                type="text"
                className="input mono"
                value={runModel}
                onChange={(e) => setRunModel(e.target.value)}
                placeholder="gemini-4-neon"
              />
            </label>

            <label className="audit-option-field">
              <span>Effort</span>
              <select
                className="input mono"
                value={runEffort}
                onChange={(e) => setRunEffort(e.target.value)}
              >
                <option value="medium">medium</option>
                <option value="high">high</option>
                <option value="xhigh">xhigh</option>
              </select>
            </label>

            <label className="audit-option-field audit-option-field-wide">
              <span>Focus components (optional, comma-separated)</span>
              <input
                type="text"
                className="input mono"
                value={focusInput}
                onChange={(e) => setFocusInput(e.target.value)}
                placeholder="e.g. crates/veil-crypto, crates/veil-server"
              />
            </label>
          </div>
        )}
      </section>

      {notice && (
        <div className={`alert-banner ${notice.kind}`} role="alert">
          <span>{notice.message}</span>
          <button
            type="button"
            className="btn btn-sm btn-ghost"
            onClick={() => setNotice(null)}
            aria-label="Dismiss message"
          >
            <X size={14} />
          </button>
        </div>
      )}

      {/* Factory Health & Bug Watch (systemic cross-run pipeline alerts) */}
      {factoryHealth && factoryHealth.alerts.length > 0 && (
        <section className="panel" id="factory-health-panel" aria-label="Factory health and bug watch">
          <div className="panel-header">
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <ShieldAlert
                size={15}
                color={
                  factoryHealth.status === 'critical'
                    ? 'var(--tone-crimson-fg)'
                    : 'var(--tone-amber-fg)'
                }
              />
              <h2 className="panel-title">Factory health &amp; bug watch</h2>
              <span
                className={`badge badge-${
                  factoryHealth.status === 'critical' ? 'crimson' : 'amber'
                }`}
              >
                {factoryHealth.alerts.length}{' '}
                {factoryHealth.alerts.length === 1 ? 'alert' : 'alerts'}
              </span>
            </div>
            <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
              Last {factoryHealth.analyzed_runs} runs
            </span>
          </div>
          <div className="panel-body" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            {factoryHealth.alerts.map((alert) => {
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
                      {alert.affected_issues.map((num) =>
                        onSelectIssue ? (
                          <button
                            key={`fh-iss-${num}`}
                            type="button"
                            className="btn btn-sm"
                            onClick={() => onSelectIssue(num)}
                          >
                            <span className="mono">#{num}</span>
                          </button>
                        ) : (
                          <span key={`fh-iss-${num}`} className="badge badge-slate mono">
                            #{num}
                          </span>
                        ),
                      )}
                      {alert.run_ids[0] && onInspectRun && (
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

      {loading ? (
        <div className="panel">
          <div className="panel-body" style={{ display: 'flex', alignItems: 'center', gap: 10, color: 'var(--text-muted)' }}>
            <Loader2 size={16} className="spin" />
            <span>Loading holistic system audits...</span>
          </div>
        </div>
      ) : !activeAudit ? (
        <div className="panel">
          <div className="panel-body audit-empty-state">
            <ShieldCheck size={32} className="audit-empty-icon" />
            <h3>No holistic system audits yet for {activeRepo}</h3>
            <p>
              Run a whole-repository Frontier audit on live{' '}
              <code>origin/{listPayload?.default_branch || 'main'}</code> to uncover cross-PR
              wiring drift, backend parity gaps, crypto/security invariants, mock-echo protocol
              bugs, and test hygiene issues.
            </p>
            <button
              type="button"
              className="btn btn-primary"
              onClick={() => void handleRunAudit()}
              disabled={startingAudit}
            >
              <Play size={14} />
              <span>Run First Holistic Audit</span>
            </button>
          </div>
        </div>
      ) : (
        <>
          {/* Live Streaming Activity Panel while running */}
          {activeAudit.status === 'running' && (
            <section className="panel audit-live-panel" id="audit-live-stream">
              <div className="panel-header">
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <Loader2 size={15} className="spin" />
                  <h3 className="panel-title">
                    Live Audit Stream — <span className="mono">{activeAudit.audit_id}</span>
                  </h3>
                </div>
                <span className="badge badge-cobalt mono">
                  {activeAudit.provider}/{activeAudit.model}
                </span>
              </div>
              <div className="panel-body">
                <div className="audit-activity-log mono">
                  {activeActivities.length === 0 ? (
                    <div className="audit-activity-row">
                      <Terminal size={13} />
                      <span>Preparing detached read-only worktree and starting Frontier auditor...</span>
                    </div>
                  ) : (
                    activeActivities.map((act, idx) => (
                      <div key={`${act.timestamp}-${idx}`} className="audit-activity-row">
                        <span className="audit-activity-time">
                          {act.timestamp ? act.timestamp.slice(11, 19) : ''}
                        </span>
                        <span className={`audit-activity-kind kind-${act.kind}`}>{act.kind}</span>
                        <span className="audit-activity-label">{act.label}</span>
                      </div>
                    ))
                  )}
                </div>
              </div>
            </section>
          )}

          {/* Failed State */}
          {activeAudit.status === 'failed' && (
            <div className="alert-banner error" role="alert">
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <AlertTriangle size={16} />
                <span>
                  Audit <code>{activeAudit.audit_id}</code> failed:{' '}
                  {activeAudit.error || 'Unknown Frontier provider error.'}
                </span>
              </div>
            </div>
          )}

          {/* Overall Grade + Executive Summary + Severity Breakdown */}
          {activeAudit.status !== 'running' && (
            <section className="panel audit-summary-panel">
              <div className="panel-body audit-summary-grid">
                <div className={`audit-grade-card ${gradeToneClass(activeAudit.overall_grade)}`}>
                  <div className="audit-grade-eyebrow">Overall Grade</div>
                  <div className="audit-grade-value" id="audit-overall-grade">
                    {activeAudit.overall_grade}
                  </div>
                  <div className="audit-grade-sub mono">{activeAudit.commit_sha || 'HEAD'}</div>
                </div>

                <div className="audit-summary-content">
                  <div className="audit-summary-header">
                    <div className="audit-summary-badges">
                      <span className="badge badge-slate">{formatTriggerLabel(activeAudit.trigger)}</span>
                      <span className="badge badge-slate mono">
                        {activeAudit.provider}/{activeAudit.model}
                      </span>
                      <span className="badge badge-slate mono">
                        <Clock size={11} /> {activeAudit.duration_seconds.toFixed(1)}s
                      </span>
                      <span className="badge badge-slate mono" title={activeAudit.created_at}>
                        {formatRelativeTime(activeAudit.created_at)}
                      </span>
                    </div>

                    {criticalHighCount > 0 && (
                      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                        <button
                          id="btn-auto-remediate-audit"
                          type="button"
                          className="btn btn-primary btn-sm"
                          disabled={autoRemediating || sendingRefinement}
                          onClick={() => void handleAutoRemediate()}
                          title="Deduplicate against open GitHub issues, group by component, run 1-Shot Fast Refine, and queue P0 stories"
                        >
                          {autoRemediating ? (
                            <Loader2 size={13} className="spin" />
                          ) : (
                            <Zap size={13} />
                          )}
                          <span>Auto-Remediate (Fast 1-Shot)</span>
                        </button>
                        <button
                          id="btn-send-all-critical-high"
                          type="button"
                          className="btn btn-sm"
                          disabled={sendingRefinement || autoRemediating}
                          onClick={() => void handleSendToRefinement('all_high_critical')}
                        >
                          {sendingRefinement ? (
                            <Loader2 size={13} className="spin" />
                          ) : (
                            <Sparkles size={13} />
                          )}
                          <span>Send All Critical/High ({criticalHighCount}) to Refinement</span>
                        </button>
                      </div>
                    )}
                  </div>

                  <p className="audit-exec-summary">{activeAudit.executive_summary}</p>

                  <div className="audit-severity-strip">
                    {ALL_SEVERITIES.map((sev) => (
                      <button
                        key={sev}
                        type="button"
                        className={`audit-sev-pill ${SEVERITY_META[sev].badgeClass} ${
                          severityFilter === sev ? 'is-selected' : ''
                        }`}
                        onClick={() =>
                          setSeverityFilter((prev) => (prev === sev ? 'all' : sev))
                        }
                      >
                        <span className="audit-sev-pill-count">{severityCounts[sev]}</span>
                        <span>{SEVERITY_META[sev].label}</span>
                      </button>
                    ))}
                    <span className="audit-token-meta mono">
                      {(
                        (activeAudit.usage?.prompt_tokens ?? 0) +
                        (activeAudit.usage?.completion_tokens ?? 0)
                      ).toLocaleString()}{' '}
                      tok · ${(activeAudit.usage?.estimated_cost_usd ?? 0).toFixed(3)}
                    </span>
                  </div>
                </div>
              </div>
            </section>
          )}

          {/* Autonomous Remediation Summary */}
          {activeAudit.status !== 'running' && activeAudit.auto_remediation && (
            <section className="panel" id="audit-auto-remediation-summary">
              <div className="panel-header">
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <Zap size={15} />
                  <h3 className="panel-title">Autonomous Remediation Summary</h3>
                  <span className="badge badge-emerald mono">
                    {activeAudit.auto_remediation.published_issue_numbers.length} published
                  </span>
                  <span className="badge badge-slate mono">
                    {activeAudit.auto_remediation.sessions_created.length} fast-refine session
                    {activeAudit.auto_remediation.sessions_created.length === 1 ? '' : 's'}
                  </span>
                  {Object.keys(activeAudit.auto_remediation.skipped_duplicate_open_issues ?? {}).length > 0 && (
                    <span className="badge badge-cobalt mono">
                      {Object.keys(activeAudit.auto_remediation.skipped_duplicate_open_issues ?? {}).length}{' '}
                      open-issue deduped
                    </span>
                  )}
                  {activeAudit.auto_remediation.capped_finding_ids.length > 0 && (
                    <span className="badge badge-amber mono">
                      {activeAudit.auto_remediation.capped_finding_ids.length} capped
                    </span>
                  )}
                </div>
                <span className="badge badge-slate mono">
                  {activeAudit.auto_remediation.priority_label} →{' '}
                  {activeAudit.auto_remediation.queue_label}
                </span>
              </div>
              <div className="panel-body" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {activeAudit.auto_remediation.batches.length > 0 && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {activeAudit.auto_remediation.batches.map((b) => (
                      <div
                        key={`${b.component}-${b.session_id || b.finding_ids.join(',')}`}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 8,
                          flexWrap: 'wrap',
                          fontSize: 12.5,
                        }}
                      >
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                          <span className="badge badge-slate mono">{b.component}</span>
                          <span className="mono" style={{ color: 'var(--text-muted)' }}>
                            {b.finding_ids.join(', ')}
                          </span>
                          {b.published_issue_numbers.map((num) => (
                            <span key={num} className="badge badge-emerald mono">
                              #{num}
                            </span>
                          ))}
                          {b.error && (
                            <span className="badge badge-crimson" title={b.error}>
                              error: {b.error}
                            </span>
                          )}
                        </div>
                        {b.session_id && (
                          <button
                            type="button"
                            className="btn btn-sm btn-ghost mono"
                            onClick={() => onOpenRefinementSession(b.session_id)}
                          >
                            <Sparkles size={12} />
                            <span>{b.session_id}</span>
                            <ArrowUpRight size={12} />
                          </button>
                        )}
                      </div>
                    ))}
                  </div>
                )}
                {activeAudit.auto_remediation.errors.length > 0 && (
                  <div className="alert-banner error" role="alert" style={{ margin: 0 }}>
                    <span>
                      {activeAudit.auto_remediation.errors.length} error(s):{' '}
                      {activeAudit.auto_remediation.errors.join(' · ')}
                    </span>
                  </div>
                )}
              </div>
            </section>
          )}

          {/* Component Scorecards Table */}
          {activeAudit.scorecards.length > 0 && (
            <section className="panel">
              <div className="panel-header">
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <Layers size={15} />
                  <h3 className="panel-title">Component Scorecards</h3>
                  <span className="badge badge-slate mono">{activeAudit.scorecards.length}</span>
                </div>
                {componentFilter && (
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    onClick={() => setComponentFilter(null)}
                  >
                    <X size={13} />
                    <span>Clear component filter ({componentFilter})</span>
                  </button>
                )}
              </div>
              <div className="panel-body" style={{ padding: 0 }}>
                <div className="audit-scorecard-table-wrap">
                  <table className="audit-scorecard-table">
                    <thead>
                      <tr>
                        <th>Component</th>
                        <th style={{ width: 90, textAlign: 'center' }}>Grade</th>
                        <th style={{ width: 110, textAlign: 'center' }}>Findings</th>
                        <th>Strengths</th>
                      </tr>
                    </thead>
                    <tbody>
                      {activeAudit.scorecards.map((sc: ComponentScorecard) => {
                        const isSelected = componentFilter === sc.component
                        const compFindings = activeAudit.findings.filter(
                          (f) => sc.finding_ids.includes(f.id) || f.component === sc.component,
                        )
                        const hasCrit = compFindings.some((f) => f.severity === 'critical')
                        const hasHigh = compFindings.some((f) => f.severity === 'high')
                        return (
                          <tr
                            key={sc.component}
                            className={`audit-scorecard-row ${isSelected ? 'is-selected' : ''}`}
                            onClick={() =>
                              setComponentFilter((prev) =>
                                prev === sc.component ? null : sc.component,
                              )
                            }
                            title="Click to filter findings by this component"
                          >
                            <td className="mono audit-comp-cell">{sc.component}</td>
                            <td style={{ textAlign: 'center' }}>
                              <span
                                className={`audit-grade-pill ${gradeToneClass(sc.grade)}`}
                              >
                                {sc.grade}
                              </span>
                            </td>
                            <td style={{ textAlign: 'center' }}>
                              <span
                                className={`badge mono ${
                                  hasCrit
                                    ? 'badge-crimson'
                                    : hasHigh
                                      ? 'badge-amber'
                                      : compFindings.length > 0
                                        ? 'badge-cobalt'
                                        : 'badge-emerald'
                                }`}
                              >
                                {compFindings.length}
                              </span>
                            </td>
                            <td className="audit-strengths-cell">
                              {sc.strengths.length > 0 ? (
                                <ul>
                                  {sc.strengths.map((st, idx) => (
                                    <li key={idx}>{st}</li>
                                  ))}
                                </ul>
                              ) : (
                                <span style={{ color: 'var(--text-muted)' }}>—</span>
                              )}
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            </section>
          )}

          {/* Filterable Findings List + Multi-Select Refinement Handoff */}
          {activeAudit.status !== 'running' && (
            <section className="panel" id="audit-findings-panel">
              <div className="panel-header audit-findings-header">
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <ShieldAlert size={15} />
                  <h3 className="panel-title">Findings</h3>
                  <span className="badge badge-slate mono">
                    {filteredFindings.length} / {activeAudit.findings.length}
                  </span>
                  {componentFilter && (
                    <span className="badge badge-cobalt mono">
                      {componentFilter}
                      <button
                        type="button"
                        className="audit-chip-clear"
                        onClick={() => setComponentFilter(null)}
                        aria-label="Clear component filter"
                      >
                        <X size={11} />
                      </button>
                    </span>
                  )}
                </div>

                <div className="audit-findings-actions">
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    onClick={toggleSelectAllVisible}
                    disabled={filteredFindings.length === 0}
                  >
                    <CheckSquare size={13} />
                    <span>{allVisibleSelected ? 'Clear selection' : 'Select visible'}</span>
                  </button>

                  <button
                    id="btn-send-selected-to-refinement"
                    type="button"
                    className="btn btn-sm btn-primary"
                    disabled={selectedFindingIds.size === 0 || sendingRefinement}
                    onClick={() =>
                      void handleSendToRefinement(Array.from(selectedFindingIds))
                    }
                  >
                    {sendingRefinement ? (
                      <Loader2 size={13} className="spin" />
                    ) : (
                      <Send size={13} />
                    )}
                    <span>
                      Send Selected to Refinement Studio
                      {selectedFindingIds.size > 0 ? ` (${selectedFindingIds.size})` : ''}
                    </span>
                  </button>
                </div>
              </div>

              {/* Filter Bar */}
              <div className="audit-filter-bar">
                <div className="audit-filter-group">
                  <Filter size={13} className="audit-filter-icon" />
                  <button
                    type="button"
                    className={`audit-filter-chip ${severityFilter === 'all' ? 'active' : ''}`}
                    onClick={() => setSeverityFilter('all')}
                  >
                    All severities
                  </button>
                  {ALL_SEVERITIES.map((sev) => (
                    <button
                      key={sev}
                      type="button"
                      className={`audit-filter-chip ${severityFilter === sev ? 'active' : ''}`}
                      onClick={() => setSeverityFilter(sev)}
                    >
                      {SEVERITY_META[sev].label} ({severityCounts[sev]})
                    </button>
                  ))}
                </div>

                <div className="audit-filter-right">
                  <select
                    aria-label="Filter by audit lens category"
                    className="input audit-category-select"
                    value={categoryFilter}
                    onChange={(e) =>
                      setCategoryFilter(e.target.value as SystemAuditCategory | 'all')
                    }
                  >
                    <option value="all">All 5 lenses & categories</option>
                    {ALL_CATEGORIES.map((cat) => (
                      <option key={cat} value={cat}>
                        {CATEGORY_LABELS[cat]}
                      </option>
                    ))}
                  </select>

                  <div className="audit-search-wrap">
                    <Search size={13} className="audit-search-icon" />
                    <input
                      type="text"
                      className="input audit-search-input"
                      placeholder="Search findings or file paths..."
                      value={searchQuery}
                      onChange={(e) => setSearchQuery(e.target.value)}
                    />
                  </div>
                </div>
              </div>

              {/* Finding Cards */}
              <div className="panel-body audit-findings-list">
                {filteredFindings.length === 0 ? (
                  <div className="audit-findings-empty">
                    {activeAudit.findings.length === 0 ? (
                      <>
                        <CheckCircle2 size={22} style={{ color: 'var(--tone-emerald-fg)' }} />
                        <span>Zero findings reported in this holistic audit.</span>
                      </>
                    ) : (
                      <span>No findings match the current severity/category filters.</span>
                    )}
                  </div>
                ) : (
                  filteredFindings.map((f) => {
                    const isExpanded = expandedIds.has(f.id)
                    const isChecked = selectedFindingIds.has(f.id)
                    return (
                      <div
                        key={f.id}
                        className={`audit-finding-card sev-${f.severity} ${
                          isChecked ? 'is-checked' : ''
                        }`}
                      >
                        <div className="audit-finding-row">
                          <label className="audit-finding-checkbox-wrap">
                            <input
                              type="checkbox"
                              checked={isChecked}
                              onChange={() => toggleSelectFinding(f.id)}
                              aria-label={`Select finding ${f.id}`}
                            />
                          </label>

                          <button
                            type="button"
                            className="audit-finding-toggle"
                            onClick={() => toggleExpand(f.id)}
                            aria-expanded={isExpanded}
                          >
                            <span className="audit-finding-chevron">
                              {isExpanded ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
                            </span>

                            <span className="mono audit-finding-id">{f.id}</span>

                            <span className={`badge ${SEVERITY_META[f.severity].badgeClass}`}>
                              {SEVERITY_META[f.severity].label}
                            </span>

                            <span className="badge badge-slate">
                              {CATEGORY_LABELS[f.category] ?? f.category}
                            </span>

                            <span className="badge badge-slate mono">{f.component}</span>

                            <span className="audit-finding-title">{f.title}</span>
                          </button>

                          {f.published_issue_numbers && f.published_issue_numbers.length > 0 && (
                            <span
                              className="badge badge-emerald mono"
                              title={`Queued via autonomous remediation: ${f.published_issue_numbers.map((n) => `#${n}`).join(', ')}`}
                            >
                              {f.published_issue_numbers.map((n) => `#${n}`).join(' ')}
                            </span>
                          )}

                          {f.refinement_session_id && (
                            <button
                              type="button"
                              className="badge badge-emerald mono audit-refinement-link"
                              onClick={() => onOpenRefinementSession(f.refinement_session_id!)}
                              title={`Open linked Refinement Studio session ${f.refinement_session_id}`}
                            >
                              <Sparkles size={11} />
                              <span>In Refinement</span>
                              <ArrowUpRight size={11} />
                            </button>
                          )}
                        </div>

                        {isExpanded && (
                          <div className="audit-finding-details">
                            <p className="audit-finding-desc">{f.description}</p>

                            {f.evidence_paths.length > 0 && (
                              <div className="audit-detail-block">
                                <div className="audit-detail-label">Evidence Paths</div>
                                <div className="audit-evidence-list">
                                  {f.evidence_paths.map((ep) => (
                                    <span key={ep} className="audit-evidence-chip mono">
                                      <FileCode2 size={12} />
                                      <span>{ep}</span>
                                    </span>
                                  ))}
                                </div>
                              </div>
                            )}

                            {f.reproduction_or_impact && (
                              <div className="audit-detail-block">
                                <div className="audit-detail-label">Reproduction / Impact</div>
                                <p className="audit-detail-text">{f.reproduction_or_impact}</p>
                              </div>
                            )}

                            {f.recommended_fix && (
                              <div className="audit-detail-block">
                                <div className="audit-detail-label">Recommended Fix</div>
                                <p className="audit-detail-text">{f.recommended_fix}</p>
                              </div>
                            )}

                            <div className="audit-finding-footer">
                              {f.refinement_session_id ? (
                                <button
                                  type="button"
                                  className="btn btn-sm btn-ghost"
                                  onClick={() => onOpenRefinementSession(f.refinement_session_id!)}
                                >
                                  <Sparkles size={13} />
                                  <span>
                                    Open Refinement Session ({f.refinement_session_id})
                                  </span>
                                </button>
                              ) : (
                                <button
                                  type="button"
                                  className="btn btn-sm"
                                  disabled={sendingRefinement}
                                  onClick={() => void handleSendToRefinement([f.id])}
                                >
                                  <Send size={13} />
                                  <span>Send {f.id} to Refinement Studio</span>
                                </button>
                              )}
                            </div>
                          </div>
                        )}
                      </div>
                    )
                  })
                )}
              </div>
            </section>
          )}
        </>
      )}
    </div>
  )
})
