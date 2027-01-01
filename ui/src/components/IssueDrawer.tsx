import {
  CheckCircle2,
  Circle,
  ExternalLink,
  Gauge,
  GitMerge,
  GitPullRequest,
  Play,
  ShieldCheck,
  Sparkles,
  Wand2,
  X,
} from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import {
  formatRelativeTime,
  formatStatusLabel,
  formatTokens,
  formatTps,
  isIssueBacklog,
  isIssueUnready,
  statusTone,
} from '../format'
import type { ExternalUATOverview, IssueDetail } from '../types'
import { HumanText } from './HumanText'
import { IssueLifecycleDiagram } from './IssueLifecycleDiagram'
import { UIVerificationPanel } from './UIVerificationPanel'

interface IssueDrawerProps {
  issueNumber: number
  demoMode: boolean
  workerBusy: boolean
  activeRunId?: string | null
  onOpenRunInMonitor?: (runId: string) => void
  externalUatDefaults?: ExternalUATOverview
  blockResolverDefaults?: {
    enabled: boolean
    provider: string
    model: string
    effort: string
  }
  onClose: () => void
  onSelectIssue: (issueNumber: number) => void
  onRunIssue: (issueNumber: number, forceRework: boolean) => void
  onMarkReady?: (issueNumber: number) => Promise<IssueDetail | null>
  onRunUat: (issueNumber: number) => void
  onResolveBlock?: (issueNumber: number) => void
  onDemoMergePr: (issueNumber: number) => void
  onInspectRun: (runId: string, eventId?: number | null) => void
  onRefineIssue?: (issueNumber: number) => void
  reconnectEpoch?: number
}

export function IssueDrawer({
  issueNumber,
  demoMode,
  workerBusy,
  activeRunId = null,
  onOpenRunInMonitor,
  externalUatDefaults,
  blockResolverDefaults,
  onClose,
  onSelectIssue,
  onRunIssue,
  onMarkReady,
  onRunUat,
  onResolveBlock,
  onDemoMergePr,
  onInspectRun,
  onRefineIssue,
  reconnectEpoch = 0,
}: IssueDrawerProps) {
  const [detail, setDetail] = useState<IssueDetail | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [forceRework, setForceRework] = useState(false)
  const [markingReady, setMarkingReady] = useState(false)
  const loadedIssueNumberRef = useRef<number | null>(null)

  useEffect(() => {
    let active = true
    const isSameIssueRefresh = loadedIssueNumberRef.current === issueNumber
    if (!isSameIssueRefresh) {
      setLoading(true)
    }
    setError(null)
    api
      .getIssueDetail(issueNumber)
      .then((data) => {
        if (!active) return
        loadedIssueNumberRef.current = data.number
        setDetail(data)
        setForceRework(data.status_label === 'status:changes-requested')
      })
      .catch((err: Error) => {
        if (!active) return
        if (!isSameIssueRefresh) {
          setError(err.message)
        }
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [issueNumber, reconnectEpoch])

  return (
    <div className="drawer-backdrop" onClick={onClose} role="dialog" aria-modal="true">
      <div className="drawer-panel" onClick={(e) => e.stopPropagation()}>
        <div className="drawer-header">
          <div style={{ minWidth: 0 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 6 }}>
              <span className="mono" style={{ fontWeight: 700, color: 'var(--text-secondary)' }}>
                #{issueNumber}
              </span>
              {detail && (
                <>
                  <span className={`priority-badge priority-${detail.priority}`}>
                    {detail.priority}
                  </span>
                  <span
                    className={`badge badge-${statusTone(
                      detail.state === 'closed'
                        ? 'pass'
                        : isIssueBacklog(detail.status_label, detail.labels)
                          ? 'status:backlog'
                          : detail.status_label || 'slate',
                    )}`}
                  >
                    {detail.state === 'closed'
                      ? 'Closed'
                      : formatStatusLabel(
                          isIssueBacklog(detail.status_label, detail.labels)
                            ? 'status:backlog'
                            : detail.status_label,
                        )}
                  </span>
                </>
              )}
            </div>
            <h2
              style={{
                margin: 0,
                fontFamily: 'var(--font-display)',
                fontSize: 17,
                lineHeight: 1.35,
              }}
            >
              {detail?.title || `Loading issue #${issueNumber}...`}
            </h2>
          </div>

          <button
            type="button"
            className="btn btn-icon btn-ghost"
            onClick={onClose}
            aria-label="Close issue drawer"
          >
            <X size={18} />
          </button>
        </div>

        <div className="drawer-body">
          {loading && <div style={{ color: 'var(--text-muted)' }}>Loading issue details...</div>}
          {error && <div className="alert-banner error">{error}</div>}

          {detail && !loading && (
            <>
              {/* Issue History Summary (always opens full view in spacious modal) */}
              <div id="issue-drawer-lifecycle">
                <h3 className="drawer-section-title">Issue history</h3>
                <IssueLifecycleDiagram
                  issueNumber={issueNumber}
                  summaryCardOnly
                  onInspectRun={(runId, eventId) => {
                    onInspectRun(runId, eventId)
                  }}
                  onSelectIssue={onSelectIssue}
                />
              </div>

              {/* Dependencies & Dependents */}
              {(detail.dependencies.length > 0 || detail.dependents.length > 0) && (
                <div>
                  <h3 className="drawer-section-title">Dependencies</h3>
                  {detail.dependencies.length > 0 && (
                    <div style={{ marginBottom: 10 }}>
                      <div style={{ fontSize: 12, color: 'var(--text-muted)', marginBottom: 5 }}>
                        Depends on
                      </div>
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 5 }}>
                        {detail.dependencies.map((d) => (
                          <button
                            key={d.number}
                            type="button"
                            className="btn btn-sm"
                            style={{ justifyContent: 'space-between', textAlign: 'left' }}
                            onClick={() => onSelectIssue(d.number)}
                          >
                            <span style={{ display: 'flex', alignItems: 'center', gap: 7, minWidth: 0 }}>
                              {d.satisfied ? (
                                <CheckCircle2 size={14} color="var(--tone-sage-fg)" />
                              ) : (
                                <Circle size={14} color="var(--tone-amber-fg)" />
                              )}
                              <span className="mono">#{d.number}</span>
                              <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
                                {d.title}
                              </span>
                            </span>
                            <span className={`badge badge-${d.satisfied ? 'sage' : 'amber'}`}>
                              {d.satisfied ? 'Closed' : formatStatusLabel(d.status_label)}
                            </span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  {detail.dependents.length > 0 && (
                    <div>
                      <div style={{ fontSize: 12, color: 'var(--text-muted)', marginBottom: 5 }}>
                        Unblocks
                      </div>
                      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                        {detail.dependents.map((dep) => (
                          <button
                            key={dep.number}
                            type="button"
                            className="btn btn-sm"
                            onClick={() => onSelectIssue(dep.number)}
                          >
                            <span className="mono">#{dep.number}</span>
                            <span>{dep.title.slice(0, 34)}{dep.title.length > 34 ? '…' : ''}</span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              )}

              {/* Open Pull Request */}
              {detail.existing_pr && (
                <div>
                  <h3 className="drawer-section-title">Pull request</h3>
                  <div
                    style={{
                      border: '1px solid var(--border-subtle)',
                      borderRadius: 'var(--radius-sm)',
                      padding: 12,
                      background: 'var(--bg-subtle)',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 8,
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 7, fontWeight: 600 }}>
                        <GitPullRequest size={15} color="var(--tone-teal-fg)" />
                        <span className="mono">PR #{detail.existing_pr.number}</span>
                      </div>
                      {detail.existing_pr.html_url && (
                        <a
                          href={detail.existing_pr.html_url}
                          target="_blank"
                          rel="noreferrer"
                          className="btn btn-sm btn-ghost"
                        >
                          <span>GitHub</span>
                          <ExternalLink size={12} />
                        </a>
                      )}
                    </div>
                    <div className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                      {detail.existing_pr.head_branch} → {detail.existing_pr.base_branch}
                    </div>
                    {detail.existing_pr.comments.length > 0 && (
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                        {detail.existing_pr.comments.map((c) => (
                          <div
                            key={c.id}
                            className="issue-reason"
                            style={{ background: 'var(--bg-surface)' }}
                          >
                            <div style={{ fontWeight: 600, fontSize: 11.5, marginBottom: 4 }}>
                              {c.author}
                            </div>
                            <HumanText
                              text={c.body}
                              kind="pr_comment"
                              context={`PR #${detail.existing_pr?.number ?? ''} comment by ${c.author || 'reviewer'}`}
                              rawRenderer={() => (
                                <div style={{ whiteSpace: 'pre-wrap', fontSize: 12.5 }}>{c.body}</div>
                              )}
                            />
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              )}

              {/* Merge Gate Settings */}
              {(detail.uat_overrides || detail.existing_pr) && (
                <div>
                  <h3 className="drawer-section-title">Merge gate</h3>
                  <div
                    style={{
                      border: '1px solid var(--border-subtle)',
                      borderRadius: 'var(--radius-sm)',
                      padding: '8px 12px',
                      background: 'var(--bg-subtle)',
                      display: 'flex',
                      flexWrap: 'wrap',
                      gap: 8,
                      alignItems: 'center',
                      fontSize: 12,
                    }}
                  >
                    <span className="badge badge-teal mono">
                      provider: {detail.uat_overrides?.provider || externalUatDefaults?.provider || 'antigravity'}
                    </span>
                    <span className="badge badge-cobalt mono">
                      model: {detail.uat_overrides?.model || externalUatDefaults?.model || 'gemini-4-neon'}
                    </span>
                    <span className="badge badge-slate mono">
                      effort: {detail.uat_overrides?.effort || externalUatDefaults?.effort || 'high'}
                    </span>
                    {(detail.uat_overrides?.skill || externalUatDefaults?.skill) && (
                      <span className="badge badge-emerald mono">
                        skill: {detail.uat_overrides?.skill || externalUatDefaults?.skill}
                      </span>
                    )}
                    {detail.uat_overrides && (
                      <span style={{ color: 'var(--text-muted)', fontSize: 11.5 }}>
                        (issue override)
                      </span>
                    )}
                  </div>
                </div>
              )}

              {/* Acceptance Criteria */}
              {detail.acceptance_criteria.length > 0 && (
                <div>
                  <h3 className="drawer-section-title">
                    Acceptance criteria ({detail.acceptance_criteria.length})
                  </h3>
                  <ul
                    style={{
                      margin: 0,
                      paddingLeft: 18,
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 5,
                      color: 'var(--text-primary)',
                    }}
                  >
                    {detail.acceptance_criteria.map((ac, idx) => (
                      <li key={idx} style={{ fontSize: 13.5 }}>
                        {ac}
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Description */}
              {detail.body && (
                <div>
                  <h3 className="drawer-section-title">Description</h3>
                  <HumanText
                    text={detail.body}
                    kind="issue_description"
                    context={`Issue #${detail.number}: ${detail.title}`}
                    className="human-surface-card"
                    rawLabel="Show raw markdown"
                    rawRenderer={() => (
                      <pre className="code-block" style={{ maxHeight: 240 }}>
                        {detail.body}
                      </pre>
                    )}
                  />
                </div>
              )}

              {/* Comments */}
              {detail.comments.length > 0 && (
                <div>
                  <h3 className="drawer-section-title">
                    Comments ({detail.comments.length})
                  </h3>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                    {detail.comments.map((c) => (
                      <div
                        key={c.id}
                        style={{
                          border: '1px solid var(--border-subtle)',
                          borderRadius: 'var(--radius-sm)',
                          padding: 10,
                          background: c.is_factory_status ? 'var(--bg-subtle)' : 'var(--bg-surface)',
                        }}
                      >
                        <div
                          style={{
                            display: 'flex',
                            justifyContent: 'space-between',
                            fontSize: 11.5,
                            color: 'var(--text-muted)',
                            marginBottom: 5,
                          }}
                        >
                          <span style={{ fontWeight: 600, color: 'var(--text-secondary)' }}>
                            {c.author || 'comment'}
                          </span>
                          <span>{formatRelativeTime(c.created_at)}</span>
                        </div>
                        <HumanText
                          text={c.body}
                          kind="issue_comment"
                          context={`Issue #${detail.number} comment by ${c.author || 'comment'}`}
                          rawRenderer={() => (
                            <div style={{ fontSize: 12.5, whiteSpace: 'pre-wrap' }}>{c.body}</div>
                          )}
                        />
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Headless UI Verification */}
              {detail.latest_ui_verification && (
                <div>
                  <h3 className="drawer-section-title">UI verification</h3>
                  <UIVerificationPanel report={detail.latest_ui_verification} compact />
                </div>
              )}

              {/* Issue Throughput (Avg & Max tok/s across runs) */}
              {detail.throughput &&
                (detail.throughput.avg_tokens_per_second > 0 ||
                  detail.throughput.max_tokens_per_second > 0) && (
                  <div id="issue-drawer-throughput">
                    <h3 className="drawer-section-title">Inference throughput</h3>
                    <div className="issue-throughput-strip">
                      <div className="issue-throughput-cell">
                        <span className="issue-throughput-label">
                          <Gauge size={12} color="var(--tone-teal-fg)" />
                          <span>Issue average</span>
                        </span>
                        <span className="issue-throughput-val mono">
                          {formatTps(detail.throughput.avg_tokens_per_second)}{' '}
                          <span className="tps-stat-unit">tok/s</span>
                        </span>
                      </div>
                      <div className="issue-throughput-cell">
                        <span className="issue-throughput-label">
                          <i className="tps-legend-dot peak" />
                          <span>Issue max (peak)</span>
                        </span>
                        <span className="issue-throughput-val mono">
                          {formatTps(detail.throughput.max_tokens_per_second)}{' '}
                          <span className="tps-stat-unit">tok/s</span>
                        </span>
                      </div>
                      <div className="issue-throughput-meta mono">
                        <span>
                          {detail.throughput.run_count}{' '}
                          {detail.throughput.run_count === 1 ? 'run' : 'runs'}
                        </span>
                        {detail.throughput.timed_completion_tokens > 0 && (
                          <span>
                            {formatTokens(detail.throughput.timed_completion_tokens)} out ·{' '}
                            {detail.throughput.generation_seconds.toFixed(1)}s
                          </span>
                        )}
                      </div>
                    </div>
                  </div>
                )}
            </>
          )}
        </div>

        {detail && (() => {
          const isBacklog = isIssueBacklog(detail.status_label, detail.labels)
          const isUnready =
            detail.state === 'open' && isIssueUnready(detail.status_label, detail.labels)
          const isBlockedOrNeedsHuman =
            detail.state === 'open' &&
            (detail.status_label === 'status:blocked' ||
              detail.status_label === 'status:needs-human')
          const canResolveBlock =
            isBlockedOrNeedsHuman &&
            Boolean(onResolveBlock) &&
            (blockResolverDefaults?.enabled ?? true)
          return (
            <>
              {isUnready && (
                <div
                  id="drawer-unready-notice"
                  style={{
                    padding: '10px 20px',
                    borderTop: '1px solid var(--border-subtle)',
                    background: 'var(--bg-subtle)',
                    fontSize: 12.5,
                    color: 'var(--text-secondary)',
                    lineHeight: 1.45,
                  }}
                >
                  {isBacklog ? (
                    <>
                      <strong>Not ready to run:</strong> This story is parked in{' '}
                      <code className="mono">status:backlog</code>. Finish refining or click{' '}
                      <strong>Mark ready</strong> to apply <code className="mono">status:ready</code>{' '}
                      before starting implementation.
                    </>
                  ) : (
                    <>
                      <strong>Not ready to run:</strong> This issue has no factory status label.
                      Click <strong>Mark ready</strong> to apply{' '}
                      <code className="mono">status:ready</code> (or refine it first) before starting
                      implementation.
                    </>
                  )}
                </div>
              )}
              <div className="drawer-footer">
                <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                  {detail.state === 'open' && !isUnready && (
                    <label className="checkbox-row">
                      <input
                        type="checkbox"
                        checked={forceRework}
                        onChange={(e) => setForceRework(e.target.checked)}
                      />
                      <span style={{ fontSize: 12.5 }}>Re-plan from scratch</span>
                    </label>
                  )}
                  {detail.html_url && (
                    <a
                      href={detail.html_url}
                      target="_blank"
                      rel="noreferrer"
                      className="btn btn-sm btn-ghost"
                    >
                      <span>GitHub</span>
                      <ExternalLink size={12} />
                    </a>
                  )}
                  {detail.state === 'open' && onRefineIssue && (
                    <button
                      id="drawer-btn-refine-issue"
                      type="button"
                      className="btn btn-sm btn-ghost"
                      title="Open this issue in Backlog Intake (optional)"
                      onClick={() => {
                        onRefineIssue(detail.number)
                      }}
                    >
                      <Sparkles size={12} />
                      <span>Open in Intake</span>
                    </button>
                  )}
                </div>

                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                  {isUnready && onMarkReady && (
                    <button
                      id="drawer-btn-mark-ready"
                      type="button"
                      className="btn btn-emerald"
                      disabled={markingReady}
                      title="Set status:ready on GitHub so this issue can be run"
                      onClick={async () => {
                        setMarkingReady(true)
                        try {
                          const updated = await onMarkReady(detail.number)
                          if (updated) {
                            setDetail(updated)
                          }
                        } finally {
                          setMarkingReady(false)
                        }
                      }}
                    >
                      <CheckCircle2 size={14} />
                      <span>{markingReady ? 'Marking ready...' : 'Mark ready'}</span>
                    </button>
                  )}
                  {activeRunId && onOpenRunInMonitor && (
                    <button
                      id="drawer-btn-open-live-run"
                      type="button"
                      className="btn btn-primary"
                      onClick={() => {
                        onOpenRunInMonitor(activeRunId)
                        onClose()
                      }}
                    >
                      <span className="conn-dot running" />
                      <span>Open in Live monitor</span>
                    </button>
                  )}
                  {canResolveBlock && onResolveBlock && (
                    <button
                      id="drawer-btn-resolve-block"
                      type="button"
                      className="btn btn-primary"
                      disabled={workerBusy || Boolean(activeRunId)}
                      title={`Diagnose and automatically fix this block with Frontier (${
                        blockResolverDefaults?.provider || externalUatDefaults?.provider || 'antigravity'
                      } / ${
                        blockResolverDefaults?.model || externalUatDefaults?.model || 'gemini-4-neon'
                      }, effort=${
                        blockResolverDefaults?.effort || externalUatDefaults?.effort || 'high'
                      })`}
                      onClick={() => {
                        onResolveBlock(detail.number)
                        onClose()
                      }}
                    >
                      <Wand2 size={14} />
                      <span>Resolve with Frontier</span>
                    </button>
                  )}
                  {detail.state === 'open' && detail.existing_pr && (
                    <button
                      id="drawer-btn-run-uat"
                      type="button"
                      className="btn btn-emerald"
                      disabled={workerBusy || Boolean(activeRunId)}
                      title={`Run merge gate (${
                        detail.uat_overrides?.provider || externalUatDefaults?.provider || 'antigravity'
                      } / ${
                        detail.uat_overrides?.model || externalUatDefaults?.model || 'gemini-4-neon'
                      }, effort=${
                        detail.uat_overrides?.effort || externalUatDefaults?.effort || 'high'
                      })`}
                      onClick={() => {
                        onRunUat(detail.number)
                        onClose()
                      }}
                    >
                      <ShieldCheck size={14} />
                      <span>Run merge gate</span>
                    </button>
                  )}
                  {demoMode &&
                    (detail.status_label === 'status:ready-for-merge' ||
                      detail.status_label === 'status:ready-for-uat') &&
                    detail.state === 'open' && (
                    <button
                      type="button"
                      className="btn"
                      onClick={() => {
                        onDemoMergePr(detail.number)
                        onClose()
                      }}
                    >
                      <GitMerge size={14} />
                      <span>Simulate merge</span>
                    </button>
                  )}
                  {detail.state === 'open' &&
                    detail.status_label?.toLowerCase() !== 'status:tracking' && (
                    <button
                      id="drawer-btn-run-issue"
                      type="button"
                      className={canResolveBlock ? 'btn' : 'btn btn-primary'}
                      disabled={workerBusy || Boolean(activeRunId) || isUnready || markingReady}
                      title={
                        activeRunId
                          ? 'This issue is already running'
                          : isUnready
                            ? isBacklog
                              ? 'Mark this backlog story as status:ready before running'
                              : 'Add status:ready (or click Mark ready) before running'
                            : undefined
                      }
                      onClick={() => {
                        onRunIssue(detail.number, forceRework)
                        onClose()
                      }}
                    >
                      <Play size={14} />
                      <span>{forceRework ? 'Re-run from Plan' : 'Run issue'}</span>
                    </button>
                  )}
                </div>
              </div>
            </>
          )
        })()}
      </div>
    </div>
  )
}
