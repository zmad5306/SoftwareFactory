import {
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  FileDiff,
  GitPullRequest,
  ShieldAlert,
  XCircle,
} from 'lucide-react'
import { useEffect, useState } from 'react'
import { api } from '../api'
import {
  formatDuration,
  formatRelativeTime,
  formatRoleName,
  formatStatusLabel,
  formatTokens,
  formatUsd,
  statusTone,
} from '../format'
import type { RoleEventArtifact, RunDetailPayload, RunSummary } from '../types'

interface RunHistoryViewProps {
  runs: RunSummary[]
  initialRunId: string | null
  runScope: 'repo' | 'all'
  activeRepo: string
  onRunScopeChange: (scope: 'repo' | 'all') => void
  onSelectIssue: (issueNumber: number) => void
}

type InspectorTab = 'timeline' | 'qa' | 'reviews' | 'diff'

export function RunHistoryView({
  runs,
  initialRunId,
  runScope,
  activeRepo,
  onRunScopeChange,
  onSelectIssue,
}: RunHistoryViewProps) {
  const [selectedRunId, setSelectedRunId] = useState<string | null>(
    () => initialRunId || runs[0]?.run_id || null,
  )
  const [statusFilter, setStatusFilter] = useState<string>('ALL')
  const [detail, setDetail] = useState<RunDetailPayload | null>(null)
  const [diffText, setDiffText] = useState<string | null>(null)
  const [activeTab, setActiveTab] = useState<InspectorTab>('timeline')
  const [expandedEventIds, setExpandedEventIds] = useState<Record<number, boolean>>({})
  const [loadedArtifacts, setLoadedArtifacts] = useState<Record<number, RoleEventArtifact>>({})
  const [loadingDetail, setLoadingDetail] = useState(false)
  const [copiedDiff, setCopiedDiff] = useState(false)

  useEffect(() => {
    if (initialRunId && runs.some((r) => r.run_id === initialRunId)) {
      setSelectedRunId(initialRunId)
    } else if (runs.length === 0) {
      setSelectedRunId(null)
      setDetail(null)
      setDiffText(null)
    } else if (!selectedRunId || !runs.some((r) => r.run_id === selectedRunId)) {
      setSelectedRunId(runs[0].run_id)
    }
  }, [initialRunId, runs, selectedRunId])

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

  const qaEvents = (detail?.events || []).filter((e) =>
    ['test', 'qa_tester', 'qa_gate'].includes(e.role),
  )
  const reviewerEvents = (detail?.events || []).filter((e) =>
    [
      'code_review',
      'security_review',
      'ux_ui_review',
      'code_reviewer',
      'security_reviewer',
      'ux_ui_reviewer',
    ].includes(e.role),
  )
  const uatEvents = (detail?.events || []).filter((e) =>
    ['accept', 'internal_uat'].includes(e.role),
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
    <section aria-label="Run History and Artifact Inspector">
      <div className="page-header">
        <div>
          <h1 className="page-title">Run History &amp; Artifact Inspector</h1>
          <p className="page-subtitle">
            Local SQLite audit trail with per-phase transcripts, deterministic Test logs,
            Review findings, Accept checklists, and final diffs.
          </p>
        </div>

        <div className="toolbar-group">
          <button
            id="btn-scope-repo"
            type="button"
            className={`toggle-chip ${runScope === 'repo' ? 'active' : ''}`}
            onClick={() => onRunScopeChange('repo')}
            title={`Show runs for ${activeRepo}`}
          >
            This Repo
          </button>
          <button
            id="btn-scope-all"
            type="button"
            className={`toggle-chip ${runScope === 'all' ? 'active' : ''}`}
            onClick={() => onRunScopeChange('all')}
            title="Show runs across all repositories"
          >
            All Repos
          </button>
          <span className="scope-divider" aria-hidden="true" />
          {[
            { key: 'ALL', label: 'All Statuses' },
            { key: 'status:ready-for-merge', label: 'Ready for Merge' },
            { key: 'status:blocked', label: 'Blocked' },
            { key: 'status:needs-human', label: 'Needs Human' },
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

      <div className="history-layout">
        {/* Left: Runs List */}
        <div className="panel">
          <div className="panel-header">
            <h2 className="panel-title">
              Recorded Runs {runScope === 'all' ? '(All Repos)' : ''}
            </h2>
            <span className="tab-count">{filteredRuns.length}</span>
          </div>
          <div className="run-list">
            {filteredRuns.length === 0 ? (
              <div className="col-empty" style={{ margin: 16 }}>
                {runScope === 'repo'
                  ? `No factory runs recorded yet for ${activeRepo}.`
                  : 'No factory runs recorded yet.'}
              </div>
            ) : (
              filteredRuns.map((r) => {
                const totalTok = r.usage.prompt_tokens + r.usage.completion_tokens
                const cachePct =
                  r.usage.prompt_tokens > 0
                    ? Math.round((r.usage.cached_tokens / r.usage.prompt_tokens) * 100)
                    : 0
                return (
                  <div
                    key={r.run_id}
                    id={`run-row-${r.run_id}`}
                    className={`run-row ${selectedRunId === r.run_id ? 'selected' : ''}`}
                    onClick={() => setSelectedRunId(r.run_id)}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                        <span className="mono" style={{ fontWeight: 700, fontSize: 12.5 }}>
                          #{r.issue_number}
                        </span>
                        {runScope === 'all' && r.target_repo && (
                          <span className="badge badge-slate mono">{r.target_repo}</span>
                        )}
                        {r.is_rework && <span className="badge badge-amber">Rework</span>}
                        {r.has_diff && (
                          <FileDiff size={13} color="var(--text-muted)" aria-label="Has diff" />
                        )}
                      </div>
                      <span className={`badge badge-${statusTone(r.final_status)}`}>
                        {formatStatusLabel(r.final_status)}
                      </span>
                    </div>

                    <div
                      style={{
                        fontSize: 13,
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
                        fontSize: 11.5,
                        color: 'var(--text-muted)',
                      }}
                    >
                      <span>
                        {formatTokens(totalTok)} tok ({cachePct}% cached) ·{' '}
                        {formatUsd(r.usage.estimated_cost_usd)}
                      </span>
                      <span>{formatRelativeTime(r.started_at)}</span>
                    </div>
                  </div>
                )
              })
            )}
          </div>
        </div>

        {/* Right: Run Artifact Inspector */}
        <div className="panel">
          {loadingDetail && (
            <div className="panel-body" style={{ color: 'var(--text-muted)' }}>
              Loading run artifacts...
            </div>
          )}

          {!loadingDetail && !detail && (
            <div className="panel-body" style={{ color: 'var(--text-muted)' }}>
              Select a recorded run from the left to inspect its transcripts, QA command evidence,
              specialist reviews, and unified diff.
            </div>
          )}

          {!loadingDetail && detail && (
            <>
              <div className="panel-header" style={{ flexWrap: 'wrap' }}>
                <div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4, flexWrap: 'wrap' }}>
                    {detail.run.target_repo && (
                      <span className="badge badge-slate mono">{detail.run.target_repo}</span>
                    )}
                    <button
                      type="button"
                      className="link-btn mono"
                      style={{ fontWeight: 700 }}
                      onClick={() => onSelectIssue(detail.run.issue_number)}
                    >
                      Issue #{detail.run.issue_number}
                    </button>
                    <span className={`badge badge-${statusTone(detail.run.final_status)}`}>
                      {formatStatusLabel(detail.run.final_status)}
                    </span>
                    {detail.run.pr_number && (
                      <span className="badge badge-teal mono">
                        <GitPullRequest size={11} />
                        PR #{detail.run.pr_number}
                      </span>
                    )}
                    <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                      {detail.run.run_id}
                    </span>
                  </div>
                  <h2 className="panel-title">{detail.run.issue_title}</h2>
                </div>

                <div
                  className="mono"
                  style={{ fontSize: 12, color: 'var(--text-secondary)', textAlign: 'right' }}
                >
                  <div>
                    {formatTokens(
                      detail.run.usage.prompt_tokens + detail.run.usage.completion_tokens,
                    )}{' '}
                    tokens · {formatUsd(detail.run.usage.estimated_cost_usd)}
                  </div>
                  <div style={{ color: 'var(--text-muted)' }}>
                    {detail.run.rework_cycles} rework ·{' '}
                    {formatDuration(detail.run.started_at, detail.run.finished_at)}
                  </div>
                </div>
              </div>

              {detail.run.reason && (
                <div style={{ padding: '10px 16px 0' }}>
                  <div
                    className={`issue-reason ${
                      detail.run.final_status === 'status:needs-human'
                        ? 'blocker'
                        : detail.run.final_status === 'status:blocked'
                          ? 'ochre'
                          : ''
                    }`}
                  >
                    {detail.run.reason}
                  </div>
                </div>
              )}

              <div className="inspector-tabs" role="tablist">
                <button
                  id="tab-run-timeline"
                  type="button"
                  role="tab"
                  aria-selected={activeTab === 'timeline'}
                  className={`inspector-tab ${activeTab === 'timeline' ? 'active' : ''}`}
                  onClick={() => setActiveTab('timeline')}
                >
                  Phase Timeline &amp; Transcripts ({detail.events.length})
                </button>
                <button
                  id="tab-run-qa"
                  type="button"
                  role="tab"
                  aria-selected={activeTab === 'qa'}
                  className={`inspector-tab ${activeTab === 'qa' ? 'active' : ''}`}
                  onClick={() => setActiveTab('qa')}
                >
                  Test ({qaEvents.length})
                </button>
                <button
                  id="tab-run-reviews"
                  type="button"
                  role="tab"
                  aria-selected={activeTab === 'reviews'}
                  className={`inspector-tab ${activeTab === 'reviews' ? 'active' : ''}`}
                  onClick={() => setActiveTab('reviews')}
                >
                  Review &amp; Accept ({reviewerEvents.length + uatEvents.length})
                </button>
                <button
                  id="tab-run-diff"
                  type="button"
                  role="tab"
                  aria-selected={activeTab === 'diff'}
                  className={`inspector-tab ${activeTab === 'diff' ? 'active' : ''}`}
                  onClick={() => setActiveTab('diff')}
                >
                  Final Diff {detail.has_diff ? '' : '(none)'}
                </button>
              </div>

              <div className="panel-body">
                {/* Tab 1: Role Timeline & Transcripts */}
                {activeTab === 'timeline' && (
                  <div>
                    {detail.events.map((ev) => {
                      const isOpen = Boolean(expandedEventIds[ev.id])
                      const artifact = loadedArtifacts[ev.id]
                      return (
                        <div key={ev.id} className="event-accordion">
                          <button
                            type="button"
                            className="event-accordion-head"
                            onClick={() => toggleEvent(ev.id)}
                          >
                            <div style={{ display: 'flex', alignItems: 'center', gap: 9 }}>
                              {isOpen ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
                              <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                                #{ev.iteration}
                              </span>
                              <strong>{formatRoleName(ev.role)}</strong>
                              <span className={`badge badge-${statusTone(ev.decision)}`}>
                                {ev.decision}
                              </span>
                              <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                                {ev.model}
                              </span>
                            </div>

                            <div className="mono" style={{ fontSize: 11.5, color: 'var(--text-secondary)' }}>
                              {formatTokens(ev.total_tokens)} tok · {formatUsd(ev.estimated_cost_usd)}
                            </div>
                          </button>

                          {isOpen && (
                            <div className="event-accordion-body">
                              <div>
                                <div className="drawer-section-title">Structured Handoff Output</div>
                                <pre className="code-block" style={{ maxHeight: 240 }}>
                                  {JSON.stringify(ev.structured_output, null, 2)}
                                </pre>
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
                                    Deterministic stage (0 LLM calls).
                                  </div>
                                ) : (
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
                                          style={{ fontSize: 12, whiteSpace: 'pre-wrap' }}
                                        >
                                          {typeof msg.content === 'string'
                                            ? msg.content
                                            : JSON.stringify(msg.content ?? msg, null, 2)}
                                        </div>
                                      </div>
                                    ))}
                                  </div>
                                )}
                              </div>
                            </div>
                          )}
                        </div>
                      )
                    })}
                  </div>
                )}

                {/* Tab 2: Test Verification Evidence */}
                {activeTab === 'qa' && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                    {qaEvents.length === 0 ? (
                      <div className="col-empty">No Test verification events recorded for this run.</div>
                    ) : (
                      qaEvents.map((ev) => {
                        const out = ev.structured_output as {
                          summary?: string
                          failures?: string[]
                          command_evidence?: {
                            name: string
                            command: string
                            exit_code: number
                            stdout?: string
                            stderr?: string
                            duration_seconds?: number
                          }[]
                        }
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
                              }}
                            >
                              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                                <strong>Step #{ev.iteration} — Test Gate</strong>
                                <span className={`badge badge-${statusTone(ev.decision)}`}>
                                  {ev.decision}
                                </span>
                                <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                                  {ev.model}
                                </span>
                              </div>
                            </div>

                            {out.summary && (
                              <p style={{ margin: '0 0 10px', fontSize: 13, color: 'var(--text-secondary)' }}>
                                {out.summary}
                              </p>
                            )}

                            {(out.command_evidence || []).map((cmd, idx) => (
                              <div key={idx} style={{ marginBottom: 10 }}>
                                <div
                                  style={{
                                    display: 'flex',
                                    justifyContent: 'space-between',
                                    alignItems: 'center',
                                    marginBottom: 4,
                                    fontSize: 12.5,
                                  }}
                                >
                                  <span className="mono">
                                    <strong>{cmd.name}</strong> · {cmd.command}
                                  </span>
                                  <span
                                    className={`badge badge-${cmd.exit_code === 0 ? 'emerald' : 'crimson'} mono`}
                                  >
                                    exit {cmd.exit_code} · {cmd.duration_seconds ?? 0}s
                                  </span>
                                </div>
                                {(cmd.stdout || cmd.stderr) && (
                                  <pre className="code-block">
                                    {[cmd.stdout, cmd.stderr].filter(Boolean).join('\n')}
                                  </pre>
                                )}
                              </div>
                            ))}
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
                        Pipeline exited before Review and Accept phases.
                      </div>
                    )}

                    {reviewerEvents.map((ev) => {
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
                      return (
                        <div
                          key={ev.id}
                          style={{
                            border: '1px solid var(--border-subtle)',
                            borderRadius: 'var(--radius-sm)',
                            padding: 14,
                          }}
                        >
                          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                              {(ev.role === 'security_review' || ev.role === 'security_reviewer') && (
                                <ShieldAlert size={15} color="var(--tone-amber-fg)" />
                              )}
                              <strong>{formatRoleName(ev.role)}</strong>
                              <span className={`badge badge-${statusTone(ev.decision)}`}>
                                {ev.decision}
                              </span>
                            </div>
                            <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                              {formatTokens(ev.total_tokens)} tok
                            </span>
                          </div>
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
                        </div>
                      )
                    })}

                    {uatEvents.map((ev) => {
                      const out = ev.structured_output as {
                        summary?: string
                        criteria_results?: { criterion: string; passed: boolean; evidence?: string }[]
                      }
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
                            <strong>Accept Phase Verification</strong>
                            <span className={`badge badge-${statusTone(ev.decision)}`}>
                              {ev.decision}
                            </span>
                          </div>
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
                        </div>
                      )
                    })}
                  </div>
                )}

                {/* Tab 4: Final Unified Diff */}
                {activeTab === 'diff' && (
                  <div>
                    {!diffText ? (
                      <div className="col-empty">
                        No final diff artifact recorded for this run (runs that stop before Publish
                        do not produce a final diff).
                      </div>
                    ) : (
                      <>
                        <div style={{ display: 'flex', justifyContent: 'flex-end', marginBottom: 8 }}>
                          <button type="button" className="btn btn-sm" onClick={copyDiff}>
                            <Copy size={12} />
                            <span>{copiedDiff ? 'Copied!' : 'Copy Diff'}</span>
                          </button>
                        </div>
                        <div className="diff-viewer">
                          {diffText.split('\n').map((line, idx) => {
                            let cls = 'diff-line'
                            if (line.startsWith('diff --git') || line.startsWith('+++') || line.startsWith('---')) {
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
                      </>
                    )}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      </div>
    </section>
  )
}
