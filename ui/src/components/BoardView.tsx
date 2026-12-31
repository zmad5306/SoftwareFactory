import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  GitMerge,
  GitPullRequest,
  Play,
  Search,
} from 'lucide-react'
import { memo, useMemo, useState } from 'react'
import { formatTokens, formatTps, formatUsd, isIssueBacklog, isIssueUnready } from '../format'
import type { BoardIssue, BoardPayload } from '../types'

interface BoardViewProps {
  board: BoardPayload
  demoMode: boolean
  workerBusy: boolean
  onSelectIssue: (issueNumber: number) => void
  onRunIssue: (issueNumber: number, forceRework: boolean) => void
  onDemoMergePr: (issueNumber: number) => void
}

export const BoardView = memo(function BoardView({
  board,
  demoMode,
  workerBusy,
  onSelectIssue,
  onRunIssue,
  onDemoMergePr,
}: BoardViewProps) {
  const [query, setQuery] = useState('')
  const [priorityFilter, setPriorityFilter] = useState<string>('ALL')
  const [phaseFilter, setPhaseFilter] = useState<string>('ALL')
  const [showDone, setShowDone] = useState(() => board.counts.done > 0 && board.totals.eligible_count === 0)
  const [showBacklog, setShowBacklog] = useState(() => board.counts.untracked > 0)
  const [showSubIssues, setShowSubIssues] = useState(false)
  const [hideEpics, setHideEpics] = useState(() =>
    board.issues.some((i) => i.labels.some((l) => l.toLowerCase() === 'epic')) &&
    board.issues.some((i) => i.labels.some((l) => l.toLowerCase() === 'story')),
  )

  const issueNumberSet = useMemo(
    () => new Set(board.issues.map((i) => i.number)),
    [board.issues],
  )

  const hiddenSubIssueCount = useMemo(
    () =>
      board.issues.filter(
        (i) => i.split_from != null && issueNumberSet.has(i.split_from),
      ).length,
    [board.issues, issueNumberSet],
  )

  const phaseLabels = useMemo(() => {
    const phases = new Set<string>()
    for (const issue of board.issues) {
      for (const lbl of issue.labels) {
        if (/^phase[-_:]?\d+/i.test(lbl)) {
          phases.add(lbl)
        }
      }
    }
    return Array.from(phases).sort()
  }, [board.issues])

  const hasEpics = useMemo(
    () => board.issues.some((i) => i.labels.some((l) => l.toLowerCase() === 'epic')),
    [board.issues],
  )

  const filteredIssues = useMemo(() => {
    const q = query.trim().toLowerCase()
    return board.issues.filter((item) => {
      if (hideEpics && item.labels.some((l) => l.toLowerCase() === 'epic')) return false
      if (!showSubIssues && item.split_from != null && issueNumberSet.has(item.split_from)) {
        return false
      }
      if (priorityFilter !== 'ALL' && item.priority !== priorityFilter) return false
      if (phaseFilter !== 'ALL' && !item.labels.includes(phaseFilter)) return false
      if (!q) return true
      return (
        item.title.toLowerCase().includes(q) ||
        `#${item.number}`.includes(q) ||
        item.reason.toLowerCase().includes(q) ||
        item.labels.some((l) => l.toLowerCase().includes(q)) ||
        Boolean(
          item.sub_issues?.some(
            (sub) =>
              `#${sub.number}`.includes(q) || sub.title.toLowerCase().includes(q),
          ),
        )
      )
    })
  }, [board.issues, query, priorityFilter, phaseFilter, hideEpics, showSubIssues, issueNumberSet])

  const byBucket = useMemo(() => {
    const untracked = filteredIssues
      .filter((i) => i.bucket === 'untracked')
      .sort((a, b) => a.number - b.number)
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
    const readyForMerge = filteredIssues.filter((i) => i.bucket === 'ready_for_merge')
    const done = filteredIssues.filter((i) => i.bucket === 'done')
    return {
      untracked,
      changesRequested,
      readyEligible,
      waitingDeps,
      inProgress,
      blockedOrHuman,
      readyForMerge,
      done,
    }
  }, [filteredIssues])

  const renderCard = (issue: BoardIssue) => {
    const isWaiting = issue.bucket === 'waiting_on_dependencies'
    const isTrackingParent = issue.status_label?.toLowerCase() === 'status:tracking'
    const isUnready =
      issue.bucket === 'untracked' || isIssueUnready(issue.status_label, issue.labels)
    const isBacklog = isIssueBacklog(issue.status_label, issue.labels)
    const canRun =
      issue.state === 'open' &&
      issue.bucket !== 'in_progress' &&
      issue.bucket !== 'done' &&
      !isTrackingParent &&
      !isUnready
    const isRework = issue.bucket === 'changes_requested'
    const subIssues = issue.sub_issues ?? []
    const subProg = issue.sub_issue_progress ?? null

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
              <span className="queue-rank" title="Queue order">
                Next #{issue.queue_position}
              </span>
            )}
          </div>
          {issue.bucket === 'needs_human' && (
            <span className="badge badge-crimson">Needs human</span>
          )}
          {issue.bucket === 'blocked' && (
            <span className="badge badge-ochre">Blocked</span>
          )}
          {issue.bucket === 'in_progress' && (
            <span className="badge badge-cobalt">Running</span>
          )}
          {issue.bucket === 'untracked' && (
            <span
              className="badge badge-slate"
              title="Open issue details to mark ready before running"
            >
              {isBacklog ? 'Backlog' : 'Untracked'}
            </span>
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

        {subIssues.length > 0 && subProg && subProg.total > 0 && (
          <div className="sub-issue-rollup" onClick={(e) => e.stopPropagation()}>
            <div className="sub-issue-bar" title={`${subProg.done}/${subProg.total} sub-issues done`}>
              {subProg.done > 0 && (
                <span
                  className="sub-issue-bar-seg done"
                  style={{ width: `${(subProg.done / subProg.total) * 100}%` }}
                />
              )}
              {subProg.in_progress + subProg.ready_for_merge + subProg.changes_requested > 0 && (
                <span
                  className="sub-issue-bar-seg active"
                  style={{
                    width: `${
                      ((subProg.in_progress + subProg.ready_for_merge + subProg.changes_requested) /
                        subProg.total) *
                      100
                    }%`,
                  }}
                />
              )}
              {subProg.needs_human + subProg.blocked > 0 && (
                <span
                  className="sub-issue-bar-seg blocked"
                  style={{
                    width: `${
                      ((subProg.needs_human + subProg.blocked) / subProg.total) * 100
                    }%`,
                  }}
                />
              )}
            </div>
            <div className="sub-issue-pill-list">
              {subIssues.map((sub) => {
                const pillTone =
                  sub.bucket === 'done'
                    ? 'done'
                    : sub.bucket === 'in_progress' || sub.bucket === 'ready_for_merge'
                      ? 'active'
                      : sub.bucket === 'needs_human' || sub.bucket === 'blocked'
                        ? 'blocked'
                        : 'pending'
                return (
                  <button
                    key={sub.number}
                    type="button"
                    className={`sub-issue-pill ${pillTone}`}
                    title={`#${sub.number}: ${sub.title} (${sub.bucket.replace(/_/g, ' ')})`}
                    onClick={() => onSelectIssue(sub.number)}
                  >
                    <span className="sub-issue-dot" />
                    <span className="mono">#{sub.number}</span>
                  </button>
                )
              })}
            </div>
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
                    title={`Closed dependency #${dep}`}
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
            {issue.throughput &&
              (issue.throughput.avg_tokens_per_second > 0 ||
                issue.throughput.max_tokens_per_second > 0) && (
                <span
                  style={{ color: 'var(--tone-teal-fg)', marginLeft: 5 }}
                  title={`Issue throughput (${issue.throughput.run_count} ${issue.throughput.run_count === 1 ? 'run' : 'runs'}) — Avg: ${formatTps(issue.throughput.avg_tokens_per_second)} tok/s · Max: ${formatTps(issue.throughput.max_tokens_per_second)} tok/s`}
                >
                  · {formatTps(issue.throughput.avg_tokens_per_second)}/{formatTps(issue.throughput.max_tokens_per_second)} t/s
                </span>
              )}
          </span>

          <div style={{ display: 'flex', gap: 6 }}>
            {demoMode && issue.bucket === 'ready_for_merge' && (
              <button
                id={`btn-merge-pr-${issue.number}`}
                type="button"
                className="btn btn-sm btn-emerald"
                onClick={() => onDemoMergePr(issue.number)}
                title="Simulate merging this pull request to close the issue and unblock dependents"
              >
                <GitMerge size={12} />
                <span>Simulate merge</span>
              </button>
            )}

            {canRun && issue.bucket !== 'ready_for_merge' && (
              <button
                id={`btn-run-issue-${issue.number}`}
                type="button"
                className="btn btn-sm"
                disabled={workerBusy}
                onClick={() => onRunIssue(issue.number, isRework)}
                title={
                  isRework
                    ? 'Run rework starting at Plan'
                    : isWaiting
                      ? 'Run this issue now despite open dependencies'
                      : 'Run this issue'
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
    <section aria-label="Issue board">
      <div className="page-header">
        <div>
          <h1 className="page-title">Issue board</h1>
          <p className="page-subtitle">
            Rework runs before ready issues (P0 to P3). Issues with open dependencies wait until
            blockers close.
          </p>
        </div>
      </div>

      {/* KPI Strip */}
      <div className="kpi-strip">
        <div className="kpi-card">
          <div className="kpi-label">Ready to run</div>
          <div className="kpi-value">
            {byBucket.readyEligible.length}
            <span className="kpi-sub">in queue</span>
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">Changes requested</div>
          <div className="kpi-value" style={{ color: byBucket.changesRequested.length > 0 ? 'var(--tone-amber-fg)' : undefined }}>
            {byBucket.changesRequested.length}
            <span className="kpi-sub">runs first</span>
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">Waiting</div>
          <div className="kpi-value">
            {byBucket.waitingDeps.length}
            <span className="kpi-sub">on dependencies</span>
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">Blocked</div>
          <div className="kpi-value" style={{ color: byBucket.blockedOrHuman.length > 0 ? 'var(--tone-crimson-fg)' : undefined }}>
            {byBucket.blockedOrHuman.length}
            <span className="kpi-sub">
              {byBucket.blockedOrHuman.filter((i) => i.bucket === 'blocked').length} blocked ·{' '}
              {byBucket.blockedOrHuman.filter((i) => i.bucket === 'needs_human').length} needs human
            </span>
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">Ready to merge</div>
          <div className="kpi-value" style={{ color: byBucket.readyForMerge.length > 0 ? 'var(--tone-teal-fg)' : undefined }}>
            {byBucket.readyForMerge.length}
            <span className="kpi-sub">open PRs</span>
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">Recent runs</div>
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
              placeholder="Filter by #number, title, or reason..."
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
              {p === 'ALL' ? 'All priorities' : p}
            </button>
          ))}
          {phaseLabels.length > 0 && (
            <select
              id="board-phase-filter"
              className="select"
              aria-label="Filter by phase"
              value={phaseFilter}
              onChange={(e) => setPhaseFilter(e.target.value)}
            >
              <option value="ALL">All phases</option>
              {phaseLabels.map((ph) => (
                <option key={ph} value={ph}>
                  {ph}
                </option>
              ))}
            </select>
          )}
        </div>

        <div className="toolbar-group">
          {hiddenSubIssueCount > 0 && (
            <button
              id="btn-toggle-sub-issues"
              type="button"
              className={`toggle-chip ${showSubIssues ? 'active' : ''}`}
              onClick={() => setShowSubIssues((v) => !v)}
              title="Toggle internal sub-issues decomposed from parent stories"
            >
              <span>
                {showSubIssues
                  ? `Showing sub-issues (${hiddenSubIssueCount})`
                  : `Sub-issues (${hiddenSubIssueCount})`}
              </span>
            </button>
          )}
          {hasEpics && (
            <button
              id="btn-toggle-epics"
              type="button"
              className={`toggle-chip ${hideEpics ? 'active' : ''}`}
              onClick={() => setHideEpics((v) => !v)}
            >
              <span>{hideEpics ? 'Stories only' : 'Showing epics'}</span>
            </button>
          )}
          {board.counts.untracked > 0 && (
            <button
              id="btn-toggle-backlog-col"
              type="button"
              className={`toggle-chip ${showBacklog ? 'active' : ''}`}
              onClick={() => setShowBacklog((v) => !v)}
            >
              <span>Backlog ({byBucket.untracked.length})</span>
            </button>
          )}
          <button
            id="btn-toggle-done-col"
            type="button"
            className={`toggle-chip ${showDone ? 'active' : ''}`}
            onClick={() => setShowDone((v) => !v)}
          >
            <CheckCircle2 size={13} />
            <span>Show done ({byBucket.done.length})</span>
          </button>
        </div>
      </div>

      {/* Kanban Columns */}
      <div
        className="board-grid"
        style={{
          gridTemplateColumns: `repeat(${
            5 + (showBacklog && board.counts.untracked > 0 ? 1 : 0) + (showDone ? 1 : 0)
          }, minmax(215px, 1fr))`,
        }}
      >
        {/* Optional Backlog / Unlabeled Column */}
        {showBacklog && board.counts.untracked > 0 && (
          <div className="board-col">
            <div className="col-header">
              <div className="col-title-wrap">
                <span className="col-dot" style={{ background: 'var(--tone-slate-fg)' }} />
                <h2 className="col-title">Backlog</h2>
              </div>
              <span className="col-count">{byBucket.untracked.length}</span>
            </div>
            {byBucket.untracked.length === 0 ? (
              <div className="col-empty">No matching backlog issues.</div>
            ) : (
              byBucket.untracked.map(renderCard)
            )}
          </div>
        )}

        {/* Column 1: Changes Requested */}
        <div className="board-col">
          <div className="col-header">
            <div className="col-title-wrap">
              <span className="col-dot amber" />
              <h2 className="col-title">Changes requested</h2>
            </div>
            <span className="col-count">{byBucket.changesRequested.length}</span>
          </div>
          {byBucket.changesRequested.length === 0 ? (
            <div className="col-empty">No issues requesting changes.</div>
          ) : (
            byBucket.changesRequested.map(renderCard)
          )}
        </div>

        {/* Column 2: Ready (Eligible + Waiting on Dependencies) */}
        <div className="board-col">
          <div className="col-header">
            <div className="col-title-wrap">
              <span className="col-dot emerald" />
              <h2 className="col-title">Ready</h2>
            </div>
            <span className="col-count">
              {byBucket.readyEligible.length + byBucket.waitingDeps.length}
            </span>
          </div>

          {byBucket.readyEligible.length > 0 && (
            <>
              <div className="col-subhead">Ready now ({byBucket.readyEligible.length})</div>
              {byBucket.readyEligible.map(renderCard)}
            </>
          )}

          {byBucket.waitingDeps.length > 0 && (
            <>
              <div className="col-subhead" style={{ display: 'flex', alignItems: 'center', gap: 5, marginTop: 8 }}>
                <Clock size={11} />
                Waiting on dependencies ({byBucket.waitingDeps.length})
              </div>
              {byBucket.waitingDeps.map(renderCard)}
            </>
          )}

          {byBucket.readyEligible.length === 0 && byBucket.waitingDeps.length === 0 && (
            <div className="col-empty">No ready issues.</div>
          )}
        </div>

        {/* Column 3: In Progress */}
        <div className="board-col">
          <div className="col-header">
            <div className="col-title-wrap">
              <span className="col-dot cobalt" />
              <h2 className="col-title">In progress</h2>
            </div>
            <span className="col-count">{byBucket.inProgress.length}</span>
          </div>
          {byBucket.inProgress.length === 0 ? (
            <div className="col-empty">No issues running.</div>
          ) : (
            byBucket.inProgress.map(renderCard)
          )}
        </div>

        {/* Column 4: Blocked & Needs Human */}
        <div className="board-col">
          <div className="col-header">
            <div className="col-title-wrap">
              <span className="col-dot crimson" />
              <h2 className="col-title">Blocked</h2>
            </div>
            <span className="col-count">{byBucket.blockedOrHuman.length}</span>
          </div>
          {byBucket.blockedOrHuman.length === 0 ? (
            <div className="col-empty">
              <AlertTriangle size={14} style={{ marginBottom: 4, opacity: 0.5 }} />
              <div>No blocked issues.</div>
            </div>
          ) : (
            byBucket.blockedOrHuman.map(renderCard)
          )}
        </div>

        {/* Column 5: Ready to Merge */}
        <div className="board-col">
          <div className="col-header">
            <div className="col-title-wrap">
              <span className="col-dot teal" />
              <h2 className="col-title">Ready to merge</h2>
            </div>
            <span className="col-count">{byBucket.readyForMerge.length}</span>
          </div>
          {byBucket.readyForMerge.length === 0 ? (
            <div className="col-empty">No pull requests waiting to merge.</div>
          ) : (
            byBucket.readyForMerge.map(renderCard)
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
              <div className="col-empty">No completed issues.</div>
            ) : (
              byBucket.done.map(renderCard)
            )}
          </div>
        )}
      </div>
    </section>
  )
})
