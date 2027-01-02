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
  Wrench,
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
  SystemAuditFindingStatus,
  SystemAuditReport,
  SystemAuditSeverity,
  SystemAuditsListPayload,
} from '../types'
import { EdgeDock, type EdgeDockTab } from './EdgeDock'
import { HumanText } from './HumanText'

type AuditDockTab = 'health' | 'scorecards' | 'remediation' | 'stream'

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
  onResolveBlock?: (issueNumber: number) => void | Promise<void>
  blockResolverEnabled?: boolean
  onFactoryHealthUpdated?: (health: FactoryHealthReport) => void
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

const FINDING_STATUS_META: Record<
  SystemAuditFindingStatus,
  { label: string; badgeClass: string }
> = {
  open: { label: 'Open', badgeClass: 'badge-slate' },
  in_refinement: { label: 'In Refinement', badgeClass: 'badge-cobalt' },
  pending_fix: { label: 'Pending Fix', badgeClass: 'badge-amber' },
  resolved: { label: 'Resolved', badgeClass: 'badge-emerald' },
}

const ALL_FINDING_STATUSES: SystemAuditFindingStatus[] = [
  'open',
  'in_refinement',
  'pending_fix',
  'resolved',
]

function getFindingStatus(finding: SystemAuditFinding): SystemAuditFindingStatus {
  if (finding.status) return finding.status
  if (finding.published_issue_numbers && finding.published_issue_numbers.length > 0) {
    return 'pending_fix'
  }
  if (finding.refinement_session_id) return 'in_refinement'
  return 'open'
}

function countByFindingStatus(
  findings: SystemAuditFinding[],
): Record<SystemAuditFindingStatus, number> {
  const counts: Record<SystemAuditFindingStatus, number> = {
    open: 0,
    in_refinement: 0,
    pending_fix: 0,
    resolved: 0,
  }
  for (const f of findings) {
    const st = getFindingStatus(f)
    counts[st] = (counts[st] || 0) + 1
  }
  return counts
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
  onResolveBlock,
  blockResolverEnabled = true,
  onFactoryHealthUpdated,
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

  // Optional run options & side dock
  const [optionsOpen, setOptionsOpen] = useState<boolean>(false)
  const [dockTab, setDockTab] = useState<AuditDockTab | null>(null)
  const [runProvider, setRunProvider] = useState<string>('')
  const [runModel, setRunModel] = useState<string>('')
  const [runEffort, setRunEffort] = useState<string>('high')
  const [focusInput, setFocusInput] = useState<string>('')

  // Filtering & selection state
  const [severityFilter, setSeverityFilter] = useState<SystemAuditSeverity | 'all'>('all')
  const [statusFilter, setStatusFilter] = useState<SystemAuditFindingStatus | 'all'>('all')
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

  const statusCounts = useMemo(
    () => countByFindingStatus(activeAudit?.findings ?? []),
    [activeAudit],
  )

  const criticalHighCount = severityCounts.critical + severityCounts.high

  const filteredFindings = useMemo(() => {
    if (!activeAudit) return []
    const q = searchQuery.trim().toLowerCase()
    return activeAudit.findings.filter((f) => {
      if (severityFilter !== 'all' && f.severity !== severityFilter) return false
      if (statusFilter !== 'all' && getFindingStatus(f) !== statusFilter) return false
      if (categoryFilter !== 'all' && f.category !== categoryFilter) return false
      if (componentFilter && f.component !== componentFilter) return false
      if (q) {
        const hay = [
          f.id,
          f.title,
          f.description,
          f.component,
          f.category,
          getFindingStatus(f),
          ...(f.published_issue_numbers ?? []).map((n) => `#${n}`),
          ...f.evidence_paths,
          f.recommended_fix,
        ]
          .join(' ')
          .toLowerCase()
        if (!hay.includes(q)) return false
      }
      return true
    })
  }, [activeAudit, severityFilter, statusFilter, categoryFilter, componentFilter, searchQuery])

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

  const [dismissingHealthId, setDismissingHealthId] = useState<string | null>(null)

  const handleDismissHealthAlert = useCallback(
    async (alertId?: string) => {
      const key = alertId || 'all'
      setDismissingHealthId(key)
      try {
        const res = await api.dismissFactoryHealthAlert(alertId)
        if (res.factory_health) {
          onFactoryHealthUpdated?.(res.factory_health)
        }
      } catch (err) {
        setNotice({
          kind: 'error',
          message: err instanceof Error ? err.message : 'Failed to dismiss Factory Health alert',
        })
      } finally {
        setDismissingHealthId(null)
      }
    },
    [onFactoryHealthUpdated],
  )

  const healthAlertCount = factoryHealth?.alerts.length ?? 0

  return (
    <section
      className="cockpit-shell cockpit-viewport-shell"
      id="system-audit-view"
      aria-label="Holistic system audit"
    >
      <div className="cockpit-cluster cockpit-viewport-frame">
        {/* Band 1: Unified Annunciator Header + Pop-Down Options Overlay */}
        <div className="cockpit-annunciator-bar" style={{ position: 'relative', zIndex: 20 }}>
          <div className="cockpit-header-primary">
            <div className="cockpit-header-id">
              <ShieldCheck size={15} color="var(--tone-cobalt-fg)" style={{ flexShrink: 0 }} />
              <h1 className="monitor-run-title">Holistic System Audit</h1>
              <span className="cockpit-mode-tag mono">
                {activeRepo}
                {listPayload?.default_branch ? `/${listPayload.default_branch}` : ''}
              </span>
              {activeAudit?.commit_sha && (
                <span className="badge badge-cobalt mono" title="Audited HEAD commit SHA">
                  <GitCommit size={11} />
                  {activeAudit.commit_sha}
                </span>
              )}
              {healthAlertCount > 0 && (
                <button
                  type="button"
                  className={`cockpit-retry-chip ${dockTab === 'health' ? 'is-active' : ''}`}
                  style={{
                    borderColor:
                      factoryHealth?.status === 'critical'
                        ? 'var(--tone-crimson-bd)'
                        : 'var(--tone-amber-bd)',
                    color:
                      factoryHealth?.status === 'critical'
                        ? 'var(--tone-crimson-fg)'
                        : 'var(--tone-amber-fg)',
                  }}
                  onClick={() => setDockTab((prev) => (prev === 'health' ? null : 'health'))}
                  title="Inspect Factory health & bug watch alerts in side panel"
                >
                  <ShieldAlert size={11} />
                  <span>
                    {healthAlertCount} health {healthAlertCount === 1 ? 'alert' : 'alerts'}
                  </span>
                </button>
              )}
            </div>

            <div className="cockpit-header-actions">
              {mergedAudits.length > 0 && (
                <select
                  id="select-audit-history"
                  aria-label="Select audit report"
                  className="select mono"
                  style={{ maxWidth: 230, fontSize: 11.5 }}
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
                className={`btn btn-sm btn-ghost ${optionsOpen ? 'active' : ''}`}
                onClick={() => setOptionsOpen((v) => !v)}
                aria-expanded={optionsOpen}
                title="Configure provider, model, effort, or focus components"
              >
                <SlidersHorizontal size={13} />
                <span>Options</span>
              </button>

              <button
                type="button"
                className="btn btn-sm btn-icon btn-ghost"
                onClick={() => void loadAudits(true)}
                title="Refresh audits"
                aria-label="Refresh audits"
              >
                <RefreshCw size={13} />
              </button>

              {runningAudit ? (
                <button
                  type="button"
                  className="btn btn-sm btn-danger"
                  onClick={() => void handleCancelAudit(runningAudit.audit_id)}
                >
                  <Square size={12} />
                  <span>Cancel</span>
                </button>
              ) : (
                <button
                  id="btn-run-holistic-audit"
                  type="button"
                  className="btn btn-sm btn-primary"
                  onClick={() => void handleRunAudit()}
                  disabled={startingAudit}
                >
                  {startingAudit ? (
                    <Loader2 size={13} className="spin" />
                  ) : (
                    <Play size={13} />
                  )}
                  <span>Run Audit</span>
                </button>
              )}
            </div>
          </div>

          <div className="cockpit-header-sub">
            <div className="cockpit-parent-crumb mono" style={{ fontSize: 11 }}>
              {listPayload && (
                <span>
                  {listPayload.merged_prs_since_last_audit} merged PR
                  {listPayload.merged_prs_since_last_audit === 1 ? '' : 's'} since last audit
                </span>
              )}
              {listPayload && listPayload.auto_trigger_every_n_merges > 0 && (
                <span>· Auto every {listPayload.auto_trigger_every_n_merges} merges</span>
              )}
              {listPayload?.auto_trigger_on_epic_complete && <span>· On Epic complete</span>}
              {demoMode && <span className="badge badge-amber mono">Demo</span>}
            </div>

            <div className="cockpit-header-meta">
              {listPayload?.auto_remediate_enabled && (
                <span
                  className="badge badge-emerald mono"
                  title={`Auto-remediates ${(listPayload.auto_remediate_severities ?? ['critical', 'high']).join('/')} findings (cap ${listPayload.auto_remediate_max_issues_per_audit ?? 6} issues/audit) via 1-Shot Fast Refine`}
                >
                  <Zap size={10} />
                  Auto-Remediate: {listPayload.auto_remediate_priority_label || 'P0'} →{' '}
                  {listPayload.auto_remediate_queue_label || 'ready'}
                </span>
              )}
              {activeAudit && activeAudit.scorecards.length > 0 && (
                <button
                  type="button"
                  className={`cockpit-pod-action ${dockTab === 'scorecards' ? 'is-active' : ''}`}
                  onClick={() =>
                    setDockTab((prev) => (prev === 'scorecards' ? null : 'scorecards'))
                  }
                >
                  <Layers size={11} />
                  <span>Scorecards ({activeAudit.scorecards.length})</span>
                </button>
              )}
              {activeAudit?.auto_remediation && (
                <button
                  type="button"
                  className={`cockpit-pod-action ${dockTab === 'remediation' ? 'is-active' : ''}`}
                  onClick={() =>
                    setDockTab((prev) => (prev === 'remediation' ? null : 'remediation'))
                  }
                >
                  <Zap size={11} />
                  <span>
                    Remediation ({activeAudit.auto_remediation.published_issue_numbers.length})
                  </span>
                </button>
              )}
              {activeAudit?.status === 'running' && (
                <button
                  type="button"
                  className={`cockpit-pod-action ${dockTab === 'stream' ? 'is-active' : ''}`}
                  onClick={() => setDockTab((prev) => (prev === 'stream' ? null : 'stream'))}
                >
                  <Loader2 size={11} className="spin" />
                  <span>Live Stream</span>
                </button>
              )}
            </div>
          </div>

          {/* Pop-down Options Overlay (floats over the audit body; zero layout shift) */}
          {optionsOpen && (
            <div className="cockpit-stage-overlay" role="region" aria-label="Audit run options">
              <div className="cockpit-stage-overlay-head">
                <div className="cockpit-stage-overlay-title">
                  <SlidersHorizontal size={13} />
                  <strong>Audit Run Options</strong>
                </div>
                <button
                  type="button"
                  className="cockpit-pod-action"
                  onClick={() => setOptionsOpen(false)}
                >
                  <span>Close</span>
                  <X size={12} />
                </button>
              </div>
              <div className="audit-options-bar" style={{ borderTop: 'none' }}>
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
                    {!listPayload?.providers?.length && (
                      <option value={runProvider || 'antigravity'}>
                        {runProvider || 'antigravity'}
                      </option>
                    )}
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
            </div>
          )}
        </div>

        {notice && (
          <div
            className={`alert-banner ${notice.kind}`}
            role="alert"
            style={{ margin: 0, borderRadius: 0, borderLeft: 'none', borderRight: 'none' }}
          >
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

        {/* Main Viewport-Locked Body */}
        {loading ? (
          <div className="cockpit-audit-center-state">
            <Loader2 size={16} className="spin" />
            <span>Loading holistic system audits...</span>
          </div>
        ) : !activeAudit ? (
          <div className="cockpit-audit-center-state">
            <div className="audit-empty-state">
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
        ) : activeAudit.status === 'running' ? (
          <div className="cockpit-audit-live-wrap" id="audit-live-stream">
            <div className="cockpit-subbar">
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <Loader2 size={14} className="spin" color="var(--tone-cobalt-fg)" />
                <span className="cockpit-bay-kicker">
                  Live Audit Stream — <span className="mono">{activeAudit.audit_id}</span>
                </span>
              </div>
              <span className="badge badge-cobalt mono">
                {activeAudit.provider}/{activeAudit.model}
              </span>
            </div>
            <div className="audit-activity-log cockpit-audit-live-log mono">
              {activeActivities.length === 0 ? (
                <div className="audit-activity-row">
                  <Terminal size={13} />
                  <span>
                    Preparing detached read-only worktree and starting Frontier auditor...
                  </span>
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
        ) : (
          <>
            {activeAudit.status === 'failed' && (
              <div
                className="alert-banner error"
                role="alert"
                style={{ margin: 0, borderRadius: 0, borderLeft: 'none', borderRight: 'none' }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <AlertTriangle size={15} />
                  <span>
                    Audit <code>{activeAudit.audit_id}</code> failed:{' '}
                    {activeAudit.error || 'Unknown Frontier provider error.'}
                  </span>
                </div>
              </div>
            )}

            {/* Band 2: Compact Grade + Executive Summary + Severity Instrument Strip */}
            <div className="cockpit-audit-summary-band">
              <div className={`audit-grade-card cockpit-audit-grade ${gradeToneClass(activeAudit.overall_grade)}`}>
                <div className="audit-grade-eyebrow">Grade</div>
                <div className="audit-grade-value" id="audit-overall-grade">
                  {activeAudit.overall_grade}
                </div>
                <div className="audit-grade-sub mono">{activeAudit.commit_sha || 'HEAD'}</div>
              </div>

              <div className="cockpit-audit-summary-main">
                <div className="cockpit-audit-summary-top">
                  <div className="audit-summary-badges">
                    <span className="badge badge-slate">{formatTriggerLabel(activeAudit.trigger)}</span>
                    <span className="badge badge-slate mono">
                      {activeAudit.provider}/{activeAudit.model}
                    </span>
                    <span className="badge badge-slate mono">
                      <Clock size={10} /> {activeAudit.duration_seconds.toFixed(1)}s
                    </span>
                    <span className="badge badge-slate mono" title={activeAudit.created_at}>
                      {formatRelativeTime(activeAudit.created_at)}
                    </span>
                    <span className="mono cockpit-bay-sub">
                      {(
                        (activeAudit.usage?.prompt_tokens ?? 0) +
                        (activeAudit.usage?.completion_tokens ?? 0)
                      ).toLocaleString()}{' '}
                      tok · ${(activeAudit.usage?.estimated_cost_usd ?? 0).toFixed(3)}
                    </span>
                  </div>

                  {criticalHighCount > 0 && (
                    <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                      <button
                        id="btn-auto-remediate-audit"
                        type="button"
                        className="btn btn-primary btn-sm"
                        disabled={autoRemediating || sendingRefinement}
                        onClick={() => void handleAutoRemediate()}
                        title="Deduplicate against open GitHub issues, group by component, run 1-Shot Fast Refine, and queue P0 stories"
                      >
                        {autoRemediating ? (
                          <Loader2 size={12} className="spin" />
                        ) : (
                          <Zap size={12} />
                        )}
                        <span>Auto-Remediate</span>
                      </button>
                      <button
                        id="btn-send-all-critical-high"
                        type="button"
                        className="btn btn-sm"
                        disabled={sendingRefinement || autoRemediating}
                        onClick={() => void handleSendToRefinement('all_high_critical')}
                      >
                        {sendingRefinement ? (
                          <Loader2 size={12} className="spin" />
                        ) : (
                          <Sparkles size={12} />
                        )}
                        <span>Refine Crit/High ({criticalHighCount})</span>
                      </button>
                    </div>
                  )}
                </div>

                <div className="cockpit-audit-exec-summary" style={{ display: 'block', WebkitLineClamp: 'unset' }}>
                  <HumanText
                    text={activeAudit.executive_summary}
                    kind="audit_summary"
                    variant="compact"
                    context={`System audit ${activeAudit.audit_id} (Grade ${activeAudit.overall_grade})`}
                  />
                </div>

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
                </div>
              </div>
            </div>

            {/* Band 3: Viewport-Locked Scrollable Findings Bay */}
            <div className="cockpit-audit-findings-bay" id="audit-findings-panel">
              <div className="audit-filter-bar cockpit-audit-filter-bar">
                <div className="audit-filter-group">
                  <ShieldAlert size={13} color="var(--text-muted)" />
                  <span className="cockpit-bay-kicker">
                    Findings ({filteredFindings.length}/{activeAudit.findings.length})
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
                  <Filter size={12} className="audit-filter-icon" />
                  <select
                    aria-label="Filter by finding status"
                    className="select"
                    style={{ fontSize: 11.5 }}
                    value={statusFilter}
                    onChange={(e) =>
                      setStatusFilter(e.target.value as SystemAuditFindingStatus | 'all')
                    }
                  >
                    <option value="all">All statuses</option>
                    {ALL_FINDING_STATUSES.map((st) => (
                      <option key={st} value={st}>
                        {FINDING_STATUS_META[st].label} ({statusCounts[st]})
                      </option>
                    ))}
                  </select>
                  <select
                    aria-label="Filter by audit lens category"
                    className="select"
                    style={{ fontSize: 11.5 }}
                    value={categoryFilter}
                    onChange={(e) =>
                      setCategoryFilter(e.target.value as SystemAuditCategory | 'all')
                    }
                  >
                    <option value="all">All lenses</option>
                    {ALL_CATEGORIES.map((cat) => (
                      <option key={cat} value={cat}>
                        {CATEGORY_LABELS[cat]}
                      </option>
                    ))}
                  </select>
                  <div className="audit-search-wrap">
                    <Search size={12} className="audit-search-icon" />
                    <input
                      type="text"
                      className="input audit-search-input"
                      placeholder="Search findings, paths, or #issue..."
                      value={searchQuery}
                      onChange={(e) => setSearchQuery(e.target.value)}
                    />
                  </div>
                </div>

                <div className="audit-findings-actions">
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    onClick={toggleSelectAllVisible}
                    disabled={filteredFindings.length === 0}
                  >
                    <CheckSquare size={12} />
                    <span>{allVisibleSelected ? 'Clear' : 'Select visible'}</span>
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
                      <Loader2 size={12} className="spin" />
                    ) : (
                      <Send size={12} />
                    )}
                    <span>
                      Send Selected
                      {selectedFindingIds.size > 0 ? ` (${selectedFindingIds.size})` : ''}
                    </span>
                  </button>
                </div>
              </div>

              <div className="audit-findings-list cockpit-audit-findings-scroll">
                {filteredFindings.length === 0 ? (
                  <div className="audit-findings-empty">
                    {activeAudit.findings.length === 0 ? (
                      <>
                        <CheckCircle2 size={22} style={{ color: 'var(--tone-emerald-fg)' }} />
                        <span>Zero findings reported in this holistic audit.</span>
                      </>
                    ) : (
                      <span>No findings match the current severity/status/category filters.</span>
                    )}
                  </div>
                ) : (
                  filteredFindings.map((f) => {
                    const isExpanded = expandedIds.has(f.id)
                    const isChecked = selectedFindingIds.has(f.id)
                    const findingStatus = getFindingStatus(f)
                    const linkedIssues = f.published_issue_numbers ?? []
                    return (
                      <div
                        key={f.id}
                        className={`audit-finding-card sev-${f.severity} status-${findingStatus} ${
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

                          <div className="audit-finding-status-group">
                            {findingStatus === 'pending_fix' && (
                              <span
                                className="badge badge-amber audit-finding-status-badge"
                                title={
                                  linkedIssues.length > 0
                                    ? `Fix issue(s) created and pending merge: ${linkedIssues.map((n) => `#${n}`).join(', ')}`
                                    : 'Fix issue created and pending resolution'
                                }
                              >
                                <Wrench size={11} />
                                <span>Pending Fix</span>
                              </span>
                            )}

                            {findingStatus === 'resolved' && (
                              <span
                                className="badge badge-emerald audit-finding-status-badge"
                                title="Linked remediation issue(s) completed"
                              >
                                <CheckCircle2 size={11} />
                                <span>Resolved</span>
                              </span>
                            )}

                            {linkedIssues.map((num) =>
                              onSelectIssue ? (
                                <button
                                  key={`find-iss-${f.id}-${num}`}
                                  type="button"
                                  className="badge badge-cobalt mono audit-issue-link"
                                  onClick={() => onSelectIssue(num)}
                                  title={`Open linked GitHub issue #${num}`}
                                >
                                  <span>#{num}</span>
                                  <ArrowUpRight size={10} />
                                </button>
                              ) : (
                                <span
                                  key={`find-iss-${f.id}-${num}`}
                                  className="badge badge-cobalt mono"
                                  title={`Linked GitHub issue #${num}`}
                                >
                                  #{num}
                                </span>
                              ),
                            )}

                            {findingStatus === 'in_refinement' && f.refinement_session_id && (
                              <button
                                type="button"
                                className="badge badge-cobalt mono audit-refinement-link"
                                onClick={() => onOpenRefinementSession(f.refinement_session_id!)}
                                title={`Open linked Refinement Studio session ${f.refinement_session_id}`}
                              >
                                <Sparkles size={11} />
                                <span>In Refinement</span>
                                <ArrowUpRight size={11} />
                              </button>
                            )}
                          </div>
                        </div>

                        {isExpanded && (() => {
                          const combinedFinding = [
                            f.description,
                            f.reproduction_or_impact
                              ? `Impact: ${f.reproduction_or_impact}`
                              : '',
                            f.recommended_fix ? `Fix: ${f.recommended_fix}` : '',
                          ]
                            .filter(Boolean)
                            .join('\n\n')
                          return (
                          <div className="audit-finding-details">
                            <HumanText
                              text={combinedFinding}
                              kind="audit_finding"
                              context={`${f.severity} ${f.category} finding: ${f.title}`}
                              rawLabel="Show full technical finding"
                              rawRenderer={() => (
                                <>
                                  <p className="audit-finding-desc">{f.description}</p>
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
                                </>
                              )}
                            />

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

                            <div className="audit-finding-footer">
                              {linkedIssues.map((num) =>
                                onSelectIssue ? (
                                  <button
                                    key={`footer-iss-${f.id}-${num}`}
                                    type="button"
                                    className="btn btn-sm"
                                    onClick={() => onSelectIssue(num)}
                                  >
                                    <span className="mono">Open Issue #{num}</span>
                                    <ArrowUpRight size={12} />
                                  </button>
                                ) : (
                                  <span
                                    key={`footer-iss-${f.id}-${num}`}
                                    className="badge badge-cobalt mono"
                                  >
                                    #{num}
                                  </span>
                                ),
                              )}
                              {f.refinement_session_id && (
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
                              )}
                              {findingStatus === 'open' && !f.refinement_session_id && (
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
                          )
                        })()}
                      </div>
                    )
                  })
                )}
              </div>
            </div>
          </>
        )}
      </div>

      {/* Right-Edge Resizable Dock: Factory Health, Scorecards, Remediation & Stream */}
      <EdgeDock<AuditDockTab>
        ariaLabel="System audit side panels"
        storageKey="vf-audit-dock-width"
        defaultWidth={540}
        activeTab={dockTab}
        onActiveTabChange={setDockTab}
        tabs={
          [
            {
              id: 'health',
              buttonId: 'btn-audit-open-health',
              label: 'Health',
              panelTitle: 'Factory Health & Bug Watch',
              icon: <ShieldAlert size={13} />,
              count: healthAlertCount,
              alert: healthAlertCount > 0,
              headerRight: factoryHealth ? (
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span className="cockpit-dock-hint mono">
                    Last {factoryHealth.analyzed_runs} runs
                  </span>
                  {factoryHealth.alerts.length > 0 && (
                    <button
                      type="button"
                      className="btn btn-sm btn-ghost"
                      disabled={dismissingHealthId !== null}
                      onClick={() => void handleDismissHealthAlert()}
                      title="Clear all current Factory Health alerts (future occurrences will re-trigger)"
                    >
                      {dismissingHealthId === 'all' ? 'Clearing...' : 'Clear all'}
                    </button>
                  )}
                </div>
              ) : undefined,
              render: () => (
                <div
                  className="cockpit-dock-scroll"
                  id="factory-health-panel"
                  style={{ display: 'flex', flexDirection: 'column', gap: 10 }}
                >
                  {!factoryHealth || factoryHealth.alerts.length === 0 ? (
                    <div className="cockpit-dock-empty">
                      No systemic pipeline alerts across recent runs.
                    </div>
                  ) : (
                    factoryHealth.alerts.map((alert) => {
                      const catLabel =
                        alert.category === 'factory_bug'
                          ? 'Factory bug'
                          : alert.category === 'sandbox_tooling'
                            ? 'Sandbox tooling'
                            : alert.category === 'efficiency'
                              ? 'Efficiency'
                              : 'Infra'
                      const badgeTone =
                        alert.category === 'factory_bug'
                          ? 'crimson'
                          : alert.category === 'sandbox_tooling'
                            ? 'cobalt'
                            : 'amber'
                      return (
                        <div
                          key={alert.id}
                          className={`plain-status-brief tone-${
                            alert.severity === 'critical' ? 'crimson' : 'amber'
                          }`}
                          style={{ marginBottom: 0 }}
                        >
                          <div className="plain-status-brief-head">
                            <span className={`badge badge-${badgeTone}`}>{catLabel}</span>
                            <strong>{alert.title}</strong>
                          </div>
                          <p className="plain-status-brief-detail">{alert.plain_english_summary}</p>
                          {alert.missing_items && alert.missing_items.length > 0 && (
                            <div style={{ display: 'flex', gap: 5, flexWrap: 'wrap', marginBottom: 4 }}>
                              {alert.missing_items.map((item) => (
                                <span
                                  key={`fh-miss-${alert.id}-${item}`}
                                  className="badge badge-slate mono"
                                  title="Missing sandbox container toolchain item"
                                >
                                  {item}
                                </span>
                              ))}
                            </div>
                          )}
                          <p className="plain-status-brief-next">
                            <span>Suggested fix:</span> {alert.suggested_fix}
                          </p>
                          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 2 }}>
                              {alert.pr_url && (
                                <a
                                  href={alert.pr_url}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="btn btn-sm btn-primary"
                                  title="Review and merge the human-gated sandbox Dockerfile fix PR"
                                >
                                  <span>
                                    {alert.pr_number
                                      ? `Review Sandbox Fix PR #${alert.pr_number}`
                                      : 'Review Sandbox Fix PR'}
                                  </span>
                                  <ArrowUpRight size={12} />
                                </a>
                              )}
                              {!alert.pr_url &&
                                alert.action_kind === 'resolve_block' &&
                                onResolveBlock &&
                                blockResolverEnabled &&
                                alert.affected_issues.length > 0 && (
                                  <button
                                    type="button"
                                    className="btn btn-sm btn-primary"
                                    onClick={() => void onResolveBlock(alert.affected_issues[0])}
                                    title={`Run Frontier Block Resolver on #${alert.affected_issues[0]} to propose a human-reviewable sandbox Dockerfile fix PR`}
                                  >
                                    <Zap size={12} />
                                    <span>
                                      Propose Sandbox Fix PR (#{alert.affected_issues[0]})
                                    </span>
                                  </button>
                                )}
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
                              <button
                                type="button"
                                className="btn btn-sm btn-ghost"
                                disabled={dismissingHealthId !== null}
                                onClick={() => void handleDismissHealthAlert(alert.id)}
                                title="Dismiss this alert once fixed (new occurrences will re-surface)"
                              >
                                <CheckCircle2 size={12} />
                                {dismissingHealthId === alert.id ? 'Clearing...' : 'Dismiss'}
                              </button>
                            </div>
                        </div>
                      )
                    })
                  )}
                </div>
              ),
            },
            ...(activeAudit && activeAudit.scorecards.length > 0
              ? [
                  {
                    id: 'scorecards' as const,
                    buttonId: 'btn-audit-open-scorecards',
                    label: 'Scorecards',
                    panelTitle: 'Component Scorecards',
                    icon: <Layers size={13} />,
                    count: activeAudit.scorecards.length,
                    headerRight: componentFilter ? (
                      <button
                        type="button"
                        className="btn btn-sm btn-ghost"
                        onClick={() => setComponentFilter(null)}
                      >
                        Clear filter
                      </button>
                    ) : undefined,
                    render: () => (
                      <div className="cockpit-dock-scroll">
                        <table className="audit-scorecard-table">
                          <thead>
                            <tr>
                              <th>Component</th>
                              <th style={{ width: 72, textAlign: 'center' }}>Grade</th>
                              <th style={{ width: 82, textAlign: 'center' }}>Findings</th>
                              <th>Strengths</th>
                            </tr>
                          </thead>
                          <tbody>
                            {activeAudit.scorecards.map((sc: ComponentScorecard) => {
                              const isSelected = componentFilter === sc.component
                              const compFindings = activeAudit.findings.filter(
                                (f) =>
                                  sc.finding_ids.includes(f.id) || f.component === sc.component,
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
                    ),
                  },
                ]
              : []),
            ...(activeAudit?.auto_remediation
              ? [
                  {
                    id: 'remediation' as const,
                    buttonId: 'btn-audit-open-remediation',
                    label: 'Remediation',
                    panelTitle: 'Autonomous Remediation',
                    icon: <Zap size={13} />,
                    count: activeAudit.auto_remediation.published_issue_numbers.length,
                    render: () => {
                      const ar = activeAudit.auto_remediation!
                      return (
                        <div
                          className="cockpit-dock-scroll"
                          id="audit-auto-remediation-summary"
                          style={{ display: 'flex', flexDirection: 'column', gap: 10 }}
                        >
                          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                            <span className="badge badge-emerald mono">
                              {ar.published_issue_numbers.length} published
                            </span>
                            <span className="badge badge-slate mono">
                              {ar.sessions_created.length} fast-refine
                            </span>
                            <span className="badge badge-slate mono">
                              {ar.priority_label} → {ar.queue_label}
                            </span>
                            {Object.keys(ar.skipped_duplicate_open_issues ?? {}).length > 0 && (
                              <span className="badge badge-cobalt mono">
                                {Object.keys(ar.skipped_duplicate_open_issues ?? {}).length} deduped
                              </span>
                            )}
                            {ar.capped_finding_ids.length > 0 && (
                              <span className="badge badge-amber mono">
                                {ar.capped_finding_ids.length} capped
                              </span>
                            )}
                          </div>
                          {ar.batches.map((b) => (
                            <div
                              key={`${b.component}-${b.session_id || b.finding_ids.join(',')}`}
                              className="cockpit-retry-card"
                              style={{ padding: '8px 10px', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap' }}
                            >
                              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                                <span className="badge badge-slate mono">{b.component}</span>
                                <span className="mono" style={{ color: 'var(--text-muted)', fontSize: 11.5 }}>
                                  {b.finding_ids.join(', ')}
                                </span>
                                {b.published_issue_numbers.map((num) =>
                                  onSelectIssue ? (
                                    <button
                                      key={num}
                                      type="button"
                                      className="badge badge-cobalt mono audit-issue-link"
                                      onClick={() => onSelectIssue(num)}
                                      title={`Open linked GitHub issue #${num}`}
                                    >
                                      <span>#{num}</span>
                                      <ArrowUpRight size={10} />
                                    </button>
                                  ) : (
                                    <span key={num} className="badge badge-emerald mono">
                                      #{num}
                                    </span>
                                  ),
                                )}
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
                          {ar.errors.length > 0 && (
                            <div className="alert-banner error" role="alert" style={{ margin: 0 }}>
                              <span>
                                {ar.errors.length} error(s): {ar.errors.join(' · ')}
                              </span>
                            </div>
                          )}
                        </div>
                      )
                    },
                  },
                ]
              : []),
            ...(activeAudit && (activeAudit.status === 'running' || activeActivities.length > 0)
              ? [
                  {
                    id: 'stream' as const,
                    buttonId: 'btn-audit-open-stream',
                    label: 'Stream',
                    panelTitle: 'Audit Activity Stream',
                    icon: <Terminal size={13} />,
                    count: activeActivities.length,
                    render: () => (
                      <div className="audit-activity-log cockpit-audit-live-log mono">
                        {activeActivities.length === 0 ? (
                          <div className="cockpit-dock-empty">No audit activity events yet.</div>
                        ) : (
                          activeActivities.map((act, idx) => (
                            <div key={`${act.timestamp}-${idx}`} className="audit-activity-row">
                              <span className="audit-activity-time">
                                {act.timestamp ? act.timestamp.slice(11, 19) : ''}
                              </span>
                              <span className={`audit-activity-kind kind-${act.kind}`}>
                                {act.kind}
                              </span>
                              <span className="audit-activity-label">{act.label}</span>
                            </div>
                          ))
                        )}
                      </div>
                    ),
                  },
                ]
              : []),
          ] satisfies EdgeDockTab<AuditDockTab>[]
        }
      />
    </section>
  )
})
