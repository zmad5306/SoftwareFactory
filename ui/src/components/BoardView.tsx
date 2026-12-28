import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  GitMerge,
  GitPullRequest,
  Play,
  Search,
} from 'lucide-react'
import { useMemo, useState } from 'react'
import { formatTokens, formatUsd } from '../format'
import type { BoardIssue, BoardPayload } from '../types'

interface BoardViewProps {
  board: BoardPayload
  demoMode: boolean
  workerBusy: boolean
  onSelectIssue: (issueNumber: number) => void
  onRunIssue: (issueNumber: number, forceRework: boolean) => void
  onDemoMergePr: (issueNumber: number) => void
}

export function BoardView({
  board,
  demoMode,
  workerBusy,
  onSelectIssue,
  onRunIssue,
  onDemoMergePr,
}: BoardViewProps) {
  const [query, setQuery] = useState('')
  const [priorityFilter, setPriorityFilter] = useState<string>('ALL')
  const [showDone, setShowDone] = useState(false)

  const filteredIssues = useMemo(() => {
    const q = query.trim().toLowerCase()
    return board.issues.filter((item) => {
      if (priorityFilter !== 'ALL' && item.priority !== priorityFilter) return false
      if (!q) return true
      return (
        item.title.toLowerCase().includes(q) ||
        `#${item.number}`.includes(q) ||
        item.reason.toLowerCase().includes(q)
      )
    })
  }, [board.issues, query, priorityFilter])

  const byBucket = useMemo(() => {
    const changesRequested = filteredIssues
      .filter((i) => i.bucket === 'changes_requested')
      .sort((a, b) => (a.queue_position ?? 999) - (b.queue_position ?? 999))
    const readyEligible = filteredIssues
      .filter((i) => i.bucket === 'ready_eligible')
      .sort((a, b) => (a.queue_position ?? 999) - (b.queue_position ?? 999))
    const waitingDeps = filteredIssues
      .filter((i) => i.bucket === 'waiting_on_dependencies')
      .sort((a, b) => a.priority_rank - b.priority_rank || a.number - b.number)
    const inProgress = filteredIssues.filter((i) => i.bucket === 'in_progress')
    const blockedOrHuman = filteredIssues
      .filter((i) => i.bucket === 'needs_human' || i.bucket === 'blocked')
      .sort((a, b) => (a.bucket === 'needs_human' ? -1 : 1) - (b.bucket === 'needs_human' ? -1 : 1))
    const readyForUat = filteredIssues.filter((i) => i.bucket === 'ready_for_uat')
    const done = filteredIssues.filter((i) => i.bucket === 'done')
    return {
      changesRequested,
      readyEligible,
      waitingDeps,
      inProgress,
      blockedOrHuman,
      readyForUat,
      done,
    }
  }, [filteredIssues])

  const renderCard = (issue: BoardIssue) => {
    const isWaiting = issue.bucket === 'waiting_on_dependencies'
    const canRun =
      issue.state === 'open' &&
      issue.bucket !== 'in_progress' &&
      issue.bucket !== 'done'
    const isRework = issue.bucket === 'changes_requested'

    return (
      <article
        key={issue.number}
        id={`issue-card-${issue.number}`}
        className={`issue-card ${isWaiting ? 'waiting' : ''}`}
        onClick={() => onSelectIssue(issue.number)}
      >
        <div className="issue-card-top">
          <div className="issue-id-group">
            <span className="issue-num">#{issue.number}</span>
            <span className={`priority-badge priority-${issue.priority}`}>
              {issue.priority}
            </span>
            {issue.queue_position !== null && (
              <span className="queue-rank" title="Deterministic scheduler execution order">
                Next #{issue.queue_position}
              </span>
            )}
          </div>
          {issue.bucket === 'needs_human' && (
            <span className="badge badge-crimson">Needs Human</span>
          )}
          {issue.bucket === 'blocked' && (
            <span className="badge badge-ochre">Blocked</span>
          )}
          {issue.bucket === 'in_progress' && (
            <span className="badge badge-cobalt">Active</span>
          )}
        </div>

        <h3 className="issue-title">{issue.title}</h3>

        {issue.reason && (
          <div
            className={`issue-reason ${
              issue.bucket === 'needs_human'
                ? 'blocker'
                : issue.bucket === 'blocked'
                  ? 'ochre'
                  : ''
            }`}
          >
            {issue.reason}
          </div>
        )}

        {(issue.depends_on.length > 0 || issue.dependents.length > 0 || issue.existing_pr) && (
          <div className="issue-meta-row">
            <div className="dep-chips">
              {issue.unmet_dependencies.map((dep) => (
                <span
                  key={`u-${dep}`}
                  className="dep-chip unmet"
                  title={`Blocked by open issue #${dep}`}
                >
                  needs #{dep}
                </span>
              ))}
              {issue.depends_on
                .filter((d) => !issue.unmet_dependencies.includes(d))
                .map((dep) => (
                  <span
                    key={`s-${dep}`}
                    className="dep-chip satisfied"
                    title={`Satisfied dependency #${dep}`}
                  >
                    ✓ #{dep}
                  </span>
                ))}
              {issue.dependents.length > 0 && (
                <span
                  className="dep-chip"
                  title={`Unblocks ${issue.dependents.map((d) => `#${d}`).join(', ')}`}
                >
                  unblocks {issue.dependents.length}
                </span>
              )}
            </div>

            {issue.existing_pr && (
              <span className="badge badge-teal mono">
                <GitPullRequest size={11} />#{issue.existing_pr.number}
              </span>
            )}
          </div>
        )}

        <div className="card-actions" onClick={(e) => e.stopPropagation()}>
          <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>
            {issue.acceptance_criteria_count} AC
            {issue.latest_run ? ` · ${formatUsd(issue.latest_run.estimated_cost_usd)}` : ''}
          </span>

          <div style={{ display: 'flex', gap: 6 }}>
            {demoMode && issue.bucket === 'ready_for_uat' && (
              <button
                id={`btn-merge-pr-${issue.number}`}
                type="button"
                className="btn btn-sm btn-emerald"
                onClick={() => onDemoMergePr(issue.number)}
                title="Simulate out-of-band PR merge to close issue and unblock dependents"
              >
                <GitMerge size={12} />
                <span>Simulate Merge</span>
              </button>
            )}

            {canRun && issue.bucket !== 'ready_for_uat' && (
              <button
                id={`btn-run-issue-${issue.number}`}
                type="button"
                className="btn btn-sm"
                disabled={workerBusy}
                onClick={() => onRunIssue(issue.number, isRework)}
                title={
                  isRework
                    ? 'Start rework run re-entering at Architect'
                    : isWaiting
                      ? 'Force run this issue now'
                      : 'Start 6-role pipeline for this issue'
                }
              >
                <Play size={11} />
                <span>{isRework ? 'Rework' : 'Run'}</span>
              </button>
            )}
          </div>
        </div>
      </article>
    )
  }

  return (
    <section aria-label="Issue Queue and Board">
      <div className="page-header">
        <div>
          <h1 className="page-title">Issue Queue &amp; Pipeline Board</h1>
          <p className="page-subtitle">
            Deterministic scheduler prioritizes <span className="mono">status:changes-requested</span>{' '}
            before <span className="mono">status:ready</span> (P0→P3) and automatically holds issues
            with open dependencies.
          </p>
        </div>
      </div>

      {/* KPI Strip */}
      <div className="kpi-strip">
        <div className="kpi-card">
          <div className="kpi-label">Eligible Queue</div>
          <div className="kpi-value">
            {board.totals.eligible_count}
            <span className="kpi-sub">next up</span>
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">Preempting Rework</div>
          <div className="kpi-value" style={{ color: board.counts.changes_requested > 0 ? 'var(--tone-amber-fg)' : undefined }}>
            {board.counts.changes_requested}
            <span className="kpi-sub">changes-req</span>
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">Waiting on Deps</div>
          <div className="kpi-value">
            {board.totals.waiting_on_deps}
            <span className="kpi-sub">held by DAG</span>
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">Blockers &amp; Escalated</div>
          <div className="kpi-value" style={{ color: board.totals.blocked_or_human > 0 ? 'var(--tone-crimson-fg)' : undefined }}>
            {board.totals.blocked_or_human}
            <span className="kpi-sub">
              {board.counts.blocked} blk · {board.counts.needs_human} hum
            </span>
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">Ready for UAT</div>
          <div className="kpi-value" style={{ color: board.counts.ready_for_uat > 0 ? 'var(--tone-teal-fg)' : undefined }}>
            {board.counts.ready_for_uat}
            <span className="kpi-sub">open PRs</span>
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">Audit Runs &amp; Spend</div>
          <div className="kpi-value">
            {board.totals.recent_runs}
            <span className="kpi-sub">
              {formatTokens(board.totals.total_tokens)} · {formatUsd(board.totals.total_cost_usd)}
            </span>
          </div>
        </div>
      </div>

      {/* Filters Toolbar */}
      <div className="toolbar-row">
        <div className="toolbar-group">
          <div className="search-wrap">
            <Search size={14} />
            <input
              id="board-search-input"
              type="text"
              className="input"
              placeholder="Filter issues by #id, title, or blocker..."
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>

          {(['ALL', 'P0', 'P1', 'P2', 'P3'] as const).map((p) => (
            <button
              key={p}
              type="button"
              className={`toggle-chip ${priorityFilter === p ? 'active' : ''}`}
              onClick={() => setPriorityFilter(p)}
            >
              {p === 'ALL' ? 'All Priorities' : p}
            </button>
          ))}
        </div>

        <div className="toolbar-group">
          <button
            id="btn-toggle-done-col"
            type="button"
            className={`toggle-chip ${showDone ? 'active' : ''}`}
            onClick={() => setShowDone((v) => !v)}
          >
            <CheckCircle2 size={13} />
            <span>Show Done ({board.counts.done})</span>
          </button>
        </div>
      </div>

      {/* Kanban Columns */}
      <div className={`board-grid ${showDone ? 'with-done' : ''}`}>
        {/* Column 1: Changes Requested */}
        <div className="board-col">
          <div className="col-header">
            <div className="col-title-wrap">
              <span className="col-dot amber" />
              <h2 className="col-title">Changes Requested</h2>
            </div>
            <span className="col-count">{byBucket.changesRequested.length}</span>
          </div>
          {byBucket.changesRequested.length === 0 ? (
            <div className="col-empty">No PRs requesting rework.</div>
          ) : (
            byBucket.changesRequested.map(renderCard)
          )}
        </div>

        {/* Column 2: Ready Queue (Eligible + Waiting on Dependencies) */}
        <div className="board-col">
          <div className="col-header">
            <div className="col-title-wrap">
              <span className="col-dot emerald" />
              <h2 className="col-title">Ready Queue</h2>
            </div>
            <span className="col-count">
              {byBucket.readyEligible.length + byBucket.waitingDeps.length}
            </span>
          </div>

          {byBucket.readyEligible.length > 0 && (
            <>
              <div className="col-subhead">Eligible Now ({byBucket.readyEligible.length})</div>
              {byBucket.readyEligible.map(renderCard)}
            </>
          )}

          {byBucket.waitingDeps.length > 0 && (
            <>
              <div className="col-subhead" style={{ display: 'flex', alignItems: 'center', gap: 5, marginTop: 8 }}>
                <Clock size={11} />
                Waiting on Dependencies ({byBucket.waitingDeps.length})
              </div>
              {byBucket.waitingDeps.map(renderCard)}
            </>
          )}

          {byBucket.readyEligible.length === 0 && byBucket.waitingDeps.length === 0 && (
            <div className="col-empty">No queued ready issues.</div>
          )}
        </div>

        {/* Column 3: In Progress */}
        <div className="board-col">
          <div className="col-header">
            <div className="col-title-wrap">
              <span className="col-dot cobalt" />
              <h2 className="col-title">In Progress</h2>
            </div>
            <span className="col-count">{byBucket.inProgress.length}</span>
          </div>
          {byBucket.inProgress.length === 0 ? (
            <div className="col-empty">Worker idle — click Run Next or any card to start.</div>
          ) : (
            byBucket.inProgress.map(renderCard)
          )}
        </div>

        {/* Column 4: Blocked & Needs Human */}
        <div className="board-col">
          <div className="col-header">
            <div className="col-title-wrap">
              <span className="col-dot crimson" />
              <h2 className="col-title">Blocked &amp; Escalated</h2>
            </div>
            <span className="col-count">{byBucket.blockedOrHuman.length}</span>
          </div>
          {byBucket.blockedOrHuman.length === 0 ? (
            <div className="col-empty">
              <AlertTriangle size={14} style={{ marginBottom: 4, opacity: 0.5 }} />
              <div>No blocked or escalated issues.</div>
            </div>
          ) : (
            byBucket.blockedOrHuman.map(renderCard)
          )}
        </div>

        {/* Column 5: Ready for UAT */}
        <div className="board-col">
          <div className="col-header">
            <div className="col-title-wrap">
              <span className="col-dot teal" />
              <h2 className="col-title">Ready for UAT</h2>
            </div>
            <span className="col-count">{byBucket.readyForUat.length}</span>
          </div>
          {byBucket.readyForUat.length === 0 ? (
            <div className="col-empty">No PRs awaiting out-of-band UAT.</div>
          ) : (
            byBucket.readyForUat.map(renderCard)
          )}
        </div>

        {/* Optional Column 6: Done */}
        {showDone && (
          <div className="board-col">
            <div className="col-header">
              <div className="col-title-wrap">
                <span className="col-dot sage" />
                <h2 className="col-title">Done</h2>
              </div>
              <span className="col-count">{byBucket.done.length}</span>
            </div>
            {byBucket.done.length === 0 ? (
              <div className="col-empty">No closed foundation issues.</div>
            ) : (
              byBucket.done.map(renderCard)
            )}
          </div>
        )}
      </div>
    </section>
  )
}
