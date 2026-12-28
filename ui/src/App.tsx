import {
  Activity,
  GitFork,
  History,
  KanbanSquare,
  X,
} from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import { api, subscribeEvents } from './api'
import { ActiveRunStrip } from './components/ActiveRunStrip'
import { BoardView } from './components/BoardView'
import { DependencyGraphView } from './components/DependencyGraphView'
import { IssueDrawer } from './components/IssueDrawer'
import { LiveMonitorView } from './components/LiveMonitorView'
import { RunHistoryView } from './components/RunHistoryView'
import { TopBar } from './components/TopBar'
import type {
  ActiveStageRecord,
  BoardPayload,
  DaemonState,
  LogEntry,
  OverviewPayload,
  RunSummary,
  RuntimeState,
  StreamEvent,
} from './types'

type ActiveView = 'board' | 'dag' | 'monitor' | 'history'

export function App() {
  const [view, setView] = useState<ActiveView>('board')
  const [overview, setOverview] = useState<OverviewPayload | null>(null)
  const [board, setBoard] = useState<BoardPayload | null>(null)
  const [runtime, setRuntime] = useState<RuntimeState | null>(null)
  const [runs, setRuns] = useState<RunSummary[]>([])
  const [selectedProfile, setSelectedProfile] = useState<string>('local')
  const [connected, setConnected] = useState<boolean>(false)
  const [refreshing, setRefreshing] = useState<boolean>(false)
  const [busyAction, setBusyAction] = useState<boolean>(false)
  const [selectedIssue, setSelectedIssue] = useState<number | null>(null)
  const [inspectRunId, setInspectRunId] = useState<string | null>(null)
  const [banner, setBanner] = useState<{ kind: 'error' | 'info'; message: string } | null>(null)
  const [theme, setTheme] = useState<'light' | 'dark'>(() => {
    const saved = window.localStorage.getItem('sf-theme')
    return saved === 'dark' ? 'dark' : 'light'
  })

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme)
    window.localStorage.setItem('sf-theme', theme)
  }, [theme])

  const loadBoardAndRuns = useCallback(async (forceRefresh = false) => {
    setRefreshing(true)
    try {
      const [boardRes, runsRes] = await Promise.all([
        api.getBoard(forceRefresh),
        api.listRuns(60),
      ])
      setBoard(boardRes)
      setRuns(runsRes.runs)
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to refresh board',
      })
    } finally {
      setRefreshing(false)
    }
  }, [])

  // Initial load
  useEffect(() => {
    let active = true
    api
      .getOverview()
      .then((ov) => {
        if (!active) return
        setOverview(ov)
        setRuntime(ov.runtime)
        setSelectedProfile(ov.active_profile)
      })
      .catch((err: Error) => {
        if (active) setBanner({ kind: 'error', message: err.message })
      })
    void loadBoardAndRuns(false)
    return () => {
      active = false
    }
  }, [loadBoardAndRuns])

  // Real-time SSE subscription
  useEffect(() => {
    const unsubscribe = subscribeEvents(
      (ev: StreamEvent) => {
        const type = ev.type

        if (type === 'snapshot' && ev.runtime) {
          setRuntime(ev.runtime as RuntimeState)
          return
        }

        if (type === 'board_updated') {
          void loadBoardAndRuns(false)
          return
        }

        if (type === 'worker_state') {
          setRuntime((prev) =>
            prev
              ? { ...prev, worker_state: ev.worker_state as 'idle' | 'running' }
              : prev,
          )
          return
        }

        if (type === 'daemon_state' && ev.daemon) {
          setRuntime((prev) =>
            prev ? { ...prev, daemon: ev.daemon as DaemonState } : prev,
          )
          return
        }

        if (type === 'log') {
          const entry = ev as unknown as LogEntry
          setRuntime((prev) =>
            prev
              ? {
                  ...prev,
                  recent_logs: [...prev.recent_logs.slice(-199), entry],
                }
              : prev,
          )
          return
        }

        if (type === 'run_started') {
          setRuntime((prev) =>
            prev
              ? {
                  ...prev,
                  worker_state: 'running',
                  last_error: null,
                  active_run: {
                    run_id: String(ev.run_id || ''),
                    issue_number: Number(ev.issue_number || 0),
                    issue_title: String(ev.issue_title || ''),
                    branch_name: String(ev.branch_name || ''),
                    is_rework: Boolean(ev.is_rework),
                    profile: String(ev.profile || selectedProfile),
                    current_stage: 'init',
                    rework_cycles: 0,
                    max_rework_cycles: Number(ev.max_rework_cycles || 3),
                    max_tokens: Number(ev.max_tokens || 250000),
                    max_cost_usd: Number(ev.max_cost_usd || 2.5),
                    usage: {
                      prompt_tokens: 0,
                      cached_tokens: 0,
                      completion_tokens: 0,
                      estimated_cost_usd: 0,
                    },
                    started_at: String(ev.timestamp || new Date().toISOString()),
                    stages: [],
                    rework_events: [],
                  },
                }
              : prev,
          )
          return
        }

        if (type === 'stage_started') {
          setRuntime((prev) => {
            if (!prev || !prev.active_run) return prev
            return {
              ...prev,
              active_run: {
                ...prev.active_run,
                current_stage: String(ev.stage || prev.active_run.current_stage),
                rework_cycles:
                  typeof ev.rework_cycles === 'number'
                    ? ev.rework_cycles
                    : prev.active_run.rework_cycles,
                usage: (ev.usage as typeof prev.active_run.usage) || prev.active_run.usage,
              },
            }
          })
          return
        }

        if (type === 'stage_completed') {
          setRuntime((prev) => {
            if (!prev || !prev.active_run) return prev
            const rec: ActiveStageRecord = {
              role: String(ev.role || ''),
              stage: String(ev.stage || ''),
              model: String(ev.model || ''),
              iteration: Number(ev.iteration || 0),
              decision: String(ev.decision || ''),
              rework_cycles: Number(ev.rework_cycles || 0),
              usage: (ev.usage as ActiveStageRecord['usage']) || {
                prompt_tokens: 0,
                cached_tokens: 0,
                completion_tokens: 0,
                estimated_cost_usd: 0,
              },
              summary: String(ev.summary || ''),
              timestamp: String(ev.timestamp || ''),
            }
            return {
              ...prev,
              active_run: {
                ...prev.active_run,
                stages: [...prev.active_run.stages, rec],
                usage:
                  (ev.total_usage as typeof prev.active_run.usage) ||
                  prev.active_run.usage,
              },
            }
          })
          return
        }

        if (type === 'rework_triggered') {
          setRuntime((prev) => {
            if (!prev || !prev.active_run) return prev
            return {
              ...prev,
              active_run: {
                ...prev.active_run,
                rework_cycles: Number(ev.rework_cycles || prev.active_run.rework_cycles),
                rework_events: [
                  ...prev.active_run.rework_events,
                  {
                    rework_cycles: Number(ev.rework_cycles || 0),
                    rejecting_gate: String(ev.rejecting_gate || ''),
                    feedback: String(ev.feedback || ''),
                    timestamp: String(ev.timestamp || ''),
                  },
                ],
              },
            }
          })
          return
        }

        if (type === 'run_finished') {
          const summary = ev.summary as RunSummary | undefined
          setRuntime((prev) =>
            prev
              ? {
                  ...prev,
                  active_run: null,
                  last_run: summary || prev.last_run,
                }
              : prev,
          )
          if (summary) {
            setBanner({
              kind: 'info',
              message: `Finished Issue #${summary.issue_number} -> ${summary.final_status}${
                summary.pr_number ? ` (PR #${summary.pr_number})` : ''
              }`,
            })
          }
          void loadBoardAndRuns(false)
          return
        }

        if (type === 'run_error') {
          const errMsg = String(ev.error || 'Run failed')
          setBanner({ kind: 'error', message: errMsg })
          setRuntime((prev) =>
            prev ? { ...prev, active_run: null, last_error: errMsg } : prev,
          )
        }
      },
      setConnected,
    )
    return unsubscribe
  }, [loadBoardAndRuns, selectedProfile])

  const handleRunNext = async () => {
    setBusyAction(true)
    setBanner(null)
    try {
      await api.runNext(selectedProfile)
      setView('monitor')
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to start next issue',
      })
    } finally {
      setBusyAction(false)
    }
  }

  const handleRunIssue = async (issueNumber: number, forceRework: boolean) => {
    setBusyAction(true)
    setBanner(null)
    try {
      await api.runIssue(issueNumber, forceRework, selectedProfile)
      setView('monitor')
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : `Failed to run issue #${issueNumber}`,
      })
    } finally {
      setBusyAction(false)
    }
  }

  const handleToggleDaemon = async () => {
    setBusyAction(true)
    setBanner(null)
    try {
      if (runtime?.daemon.running) {
        await api.stopDaemon()
      } else {
        await api.startDaemon(overview?.poll_interval_seconds, selectedProfile)
      }
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to toggle daemon',
      })
    } finally {
      setBusyAction(false)
    }
  }

  const handleStartDaemon = async (intervalSeconds: number) => {
    setBusyAction(true)
    setBanner(null)
    try {
      await api.startDaemon(intervalSeconds, selectedProfile)
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to start daemon',
      })
    } finally {
      setBusyAction(false)
    }
  }

  const handleStopDaemon = async () => {
    setBusyAction(true)
    try {
      await api.stopDaemon()
    } finally {
      setBusyAction(false)
    }
  }

  const handleDemoMergePr = async (issueNumber: number) => {
    setBusyAction(true)
    setBanner(null)
    try {
      const res = await api.demoMergePr(issueNumber)
      const unblockedText =
        res.affected_dependents.length > 0
          ? ` — unblocked ${res.affected_dependents.map((n) => `#${n}`).join(', ')}`
          : ''
      setBanner({
        kind: 'info',
        message: `Simulated merge for #${issueNumber}${unblockedText}`,
      })
      await loadBoardAndRuns(true)
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to simulate merge',
      })
    } finally {
      setBusyAction(false)
    }
  }

  const handleInspectRun = (runId: string) => {
    setInspectRunId(runId)
    setView('history')
  }

  return (
    <div className="app-shell">
      <TopBar
        overview={overview}
        runtime={runtime}
        connected={connected}
        selectedProfile={selectedProfile}
        onProfileChange={setSelectedProfile}
        onRunNext={handleRunNext}
        onToggleDaemon={handleToggleDaemon}
        onRefresh={() => void loadBoardAndRuns(true)}
        refreshing={refreshing}
        busyAction={busyAction}
        theme={theme}
        onToggleTheme={() => setTheme((t) => (t === 'light' ? 'dark' : 'light'))}
      />

      {/* Primary View Navigation */}
      <nav className="subnav" aria-label="Dashboard views">
        <div className="nav-tabs">
          <button
            id="nav-tab-board"
            type="button"
            className={`nav-tab ${view === 'board' ? 'active' : ''}`}
            onClick={() => setView('board')}
          >
            <KanbanSquare size={15} />
            <span>Queue &amp; Board</span>
            {board && <span className="tab-count">{board.totals.open_issues}</span>}
          </button>

          <button
            id="nav-tab-dag"
            type="button"
            className={`nav-tab ${view === 'dag' ? 'active' : ''}`}
            onClick={() => setView('dag')}
          >
            <GitFork size={15} />
            <span>Dependency DAG</span>
            {board && board.totals.waiting_on_deps + board.totals.blocked_or_human > 0 && (
              <span className="tab-count alert">
                {board.totals.waiting_on_deps + board.totals.blocked_or_human}
              </span>
            )}
          </button>

          <button
            id="nav-tab-monitor"
            type="button"
            className={`nav-tab ${view === 'monitor' ? 'active' : ''}`}
            onClick={() => setView('monitor')}
          >
            <Activity size={15} />
            <span>Live Monitor</span>
            {runtime?.active_run && <span className="conn-dot running" />}
          </button>

          <button
            id="nav-tab-history"
            type="button"
            className={`nav-tab ${view === 'history' ? 'active' : ''}`}
            onClick={() => setView('history')}
          >
            <History size={15} />
            <span>Run History</span>
            <span className="tab-count">{runs.length}</span>
          </button>
        </div>

        <div className="subnav-meta">
          {overview && (
            <span className="mono">
              Cap: {overview.guardrails.max_rework_cycles} rework ·{' '}
              {(overview.guardrails.max_tokens_per_issue / 1000).toFixed(0)}k tok · $
              {overview.guardrails.max_cost_usd_per_issue.toFixed(2)}
            </span>
          )}
        </div>
      </nav>

      {/* Active Run Banner across non-monitor views */}
      {runtime?.active_run && view !== 'monitor' && (
        <ActiveRunStrip
          activeRun={runtime.active_run}
          onOpenMonitor={() => setView('monitor')}
        />
      )}

      <main className="main-content">
        {banner && (
          <div className={`alert-banner ${banner.kind}`} role="alert">
            <span>{banner.message}</span>
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => setBanner(null)}
              aria-label="Dismiss notification"
            >
              <X size={14} />
            </button>
          </div>
        )}

        {!board || !overview || !runtime ? (
          <div className="panel">
            <div className="panel-body" style={{ color: 'var(--text-muted)' }}>
              Connecting to SoftwareFactory control plane...
            </div>
          </div>
        ) : (
          <>
            {view === 'board' && (
              <BoardView
                board={board}
                demoMode={overview.demo_mode}
                workerBusy={runtime.worker_state === 'running'}
                onSelectIssue={setSelectedIssue}
                onRunIssue={handleRunIssue}
                onDemoMergePr={handleDemoMergePr}
              />
            )}

            {view === 'dag' && (
              <DependencyGraphView
                board={board}
                demoMode={overview.demo_mode}
                workerBusy={runtime.worker_state === 'running'}
                onSelectIssue={setSelectedIssue}
                onRunIssue={handleRunIssue}
                onDemoMergePr={handleDemoMergePr}
              />
            )}

            {view === 'monitor' && (
              <LiveMonitorView
                overview={overview}
                board={board}
                runtime={runtime}
                selectedProfile={selectedProfile}
                onRunNext={handleRunNext}
                onRunIssue={handleRunIssue}
                onStartDaemon={handleStartDaemon}
                onStopDaemon={handleStopDaemon}
                onInspectRun={handleInspectRun}
              />
            )}

            {view === 'history' && (
              <RunHistoryView
                runs={runs}
                initialRunId={inspectRunId}
                onSelectIssue={setSelectedIssue}
              />
            )}
          </>
        )}
      </main>

      {selectedIssue !== null && overview && runtime && (
        <IssueDrawer
          issueNumber={selectedIssue}
          demoMode={overview.demo_mode}
          workerBusy={runtime.worker_state === 'running'}
          onClose={() => setSelectedIssue(null)}
          onSelectIssue={(num) => setSelectedIssue(num)}
          onRunIssue={handleRunIssue}
          onDemoMergePr={handleDemoMergePr}
          onInspectRun={handleInspectRun}
        />
      )}
    </div>
  )
}

export default App
