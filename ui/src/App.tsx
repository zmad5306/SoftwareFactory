import {
  Activity,
  GitFork,
  History,
  KanbanSquare,
  X,
} from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import {
  notifyAndroidBridgeReady,
  notifyAndroidTheme,
  setAndroidSwipeRefreshEnabled,
} from './androidBridge'
import { api, subscribeEvents } from './api'
import { ActiveRunStrip } from './components/ActiveRunStrip'
import { BoardView } from './components/BoardView'
import { DependencyGraphView } from './components/DependencyGraphView'
import { GitHubAppModal } from './components/GitHubAppModal'
import { IssueDrawer } from './components/IssueDrawer'
import { LiveMonitorView } from './components/LiveMonitorView'
import { RepoManagerModal } from './components/RepoManagerModal'
import { RunHistoryView } from './components/RunHistoryView'
import { TopBar } from './components/TopBar'
import type {
  BoardPayload,
  DaemonState,
  GitHubAuthStatus,
  LogEntry,
  OverviewPayload,
  ReposPayload,
  RunSummary,
  RuntimeState,
  StreamEvent,
} from './types'

type ActiveView = 'board' | 'dag' | 'monitor' | 'history'

function readInitialGitHubCallback(): {
  openModal: boolean
  banner: { kind: 'error' | 'info'; message: string } | null
} {
  const params = new URLSearchParams(window.location.search)
  const ghStatus = params.get('github_app')
  if (ghStatus === 'connected') {
    const slug = params.get('slug')
    return {
      openModal: true,
      banner: {
        kind: 'info',
        message: `Connected GitHub App${slug ? ` (${slug})` : ''}. Install it on your repositories to start running issues.`,
      },
    }
  }
  if (ghStatus === 'error') {
    return {
      openModal: true,
      banner: {
        kind: 'error',
        message: params.get('message') || 'GitHub App setup failed.',
      },
    }
  }
  return { openModal: false, banner: null }
}

export function App() {
  const [initialCallback] = useState(readInitialGitHubCallback)
  const [view, setView] = useState<ActiveView>('board')
  const [overview, setOverview] = useState<OverviewPayload | null>(null)
  const [reposData, setReposData] = useState<ReposPayload | null>(null)
  const [repoModalOpen, setRepoModalOpen] = useState<boolean>(false)
  const [githubModalOpen, setGithubModalOpen] = useState<boolean>(initialCallback.openModal)
  const [runScope, setRunScope] = useState<'repo' | 'all'>('repo')
  const [board, setBoard] = useState<BoardPayload | null>(null)
  const [runtime, setRuntime] = useState<RuntimeState | null>(null)
  const [runs, setRuns] = useState<RunSummary[]>([])
  const [selectedProfile, setSelectedProfile] = useState<string>('local')
  const [connected, setConnected] = useState<boolean>(false)
  const [refreshing, setRefreshing] = useState<boolean>(false)
  const [busyAction, setBusyAction] = useState<boolean>(false)
  const [selectedIssue, setSelectedIssue] = useState<number | null>(null)
  const [inspectRunId, setInspectRunId] = useState<string | null>(null)
  const [banner, setBanner] = useState<{ kind: 'error' | 'info'; message: string } | null>(
    initialCallback.banner,
  )
  const [theme, setTheme] = useState<'light' | 'dark'>(() => {
    const saved = window.localStorage.getItem('sf-theme')
    return saved === 'dark' ? 'dark' : 'light'
  })

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme)
    window.localStorage.setItem('sf-theme', theme)
    notifyAndroidTheme(theme)
  }, [theme])

  useEffect(() => {
    notifyAndroidBridgeReady()
  }, [])

  // Clean callback query params from the URL bar after GitHub App Manifest redirect
  useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    if (params.has('github_app')) {
      window.history.replaceState({}, document.title, window.location.pathname)
    }
  }, [])

  useEffect(() => {
    setAndroidSwipeRefreshEnabled(
      view !== 'dag' && selectedIssue === null && !repoModalOpen && !githubModalOpen,
    )
  }, [view, selectedIssue, repoModalOpen, githubModalOpen])

  useEffect(() => {
    const overlayOpen = githubModalOpen || repoModalOpen || selectedIssue !== null
    if (!overlayOpen) return

    const html = document.documentElement
    const body = document.body
    const prevHtmlOverflow = html.style.overflow
    const prevBodyOverflow = body.style.overflow
    const prevBodyPaddingRight = body.style.paddingRight
    const scrollbarWidth = window.innerWidth - html.clientWidth

    html.style.overflow = 'hidden'
    body.style.overflow = 'hidden'
    if (scrollbarWidth > 0) {
      body.style.paddingRight = `${scrollbarWidth}px`
    }

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      if (githubModalOpen) {
        setGithubModalOpen(false)
      } else if (repoModalOpen) {
        setRepoModalOpen(false)
      } else if (selectedIssue !== null) {
        setSelectedIssue(null)
      }
    }
    window.addEventListener('keydown', onKeyDown)

    return () => {
      html.style.overflow = prevHtmlOverflow
      body.style.overflow = prevBodyOverflow
      body.style.paddingRight = prevBodyPaddingRight
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [githubModalOpen, repoModalOpen, selectedIssue])

  useEffect(() => {
    window.__sfHandleBack = () => {
      if (githubModalOpen) {
        setGithubModalOpen(false)
        return true
      }
      if (repoModalOpen) {
        setRepoModalOpen(false)
        return true
      }
      if (selectedIssue !== null) {
        setSelectedIssue(null)
        return true
      }
      if (view !== 'board') {
        setView('board')
        return true
      }
      return false
    }
    return () => {
      delete window.__sfHandleBack
    }
  }, [githubModalOpen, repoModalOpen, selectedIssue, view])

  const loadBoardAndRuns = useCallback(
    async (forceRefresh = false, scopeOverride?: 'repo' | 'all') => {
      const scope = scopeOverride ?? runScope
      setRefreshing(true)
      try {
        const [boardRes, runsRes] = await Promise.all([
          api.getBoard(forceRefresh),
          api.listRuns(60, scope),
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
    },
    [runScope],
  )

  const reloadOverviewAndRepos = useCallback(async () => {
    try {
      const [ov, repos] = await Promise.all([api.getOverview(), api.listRepos()])
      setOverview(ov)
      setRuntime(ov.runtime)
      setSelectedProfile(ov.active_profile)
      setReposData(repos)
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to load workspace overview',
      })
    }
  }, [])

  // Initial load
  useEffect(() => {
    void reloadOverviewAndRepos()
  }, [reloadOverviewAndRepos])

  // Load board & runs initially and whenever runScope changes
  useEffect(() => {
    void loadBoardAndRuns(false)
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

        if (type === 'profile_switched') {
          const updatedOverview = ev.overview as OverviewPayload | undefined
          if (updatedOverview) {
            setOverview(updatedOverview)
            setSelectedProfile(updatedOverview.active_profile)
            if (updatedOverview.runtime?.daemon) {
              setRuntime((prev) =>
                prev ? { ...prev, daemon: updatedOverview.runtime.daemon } : prev,
              )
            }
          } else if (typeof ev.active_profile === 'string') {
            setSelectedProfile(ev.active_profile)
          }
          return
        }

        if (type === 'github_auth_updated' && ev.github_auth) {
          const auth = ev.github_auth as GitHubAuthStatus
          setOverview((prev) => (prev ? { ...prev, github_auth: auth } : prev))
          return
        }

        if (type === 'repos_updated' && ev.repos) {
          const updated = ev.repos as ReposPayload
          setReposData(updated)
          setOverview((prev) =>
            prev ? { ...prev, repos_dir: updated.repos_dir } : prev,
          )
          return
        }

        if (type === 'repo_switched') {
          const updated = ev.repos as ReposPayload | undefined
          if (updated) {
            setReposData(updated)
            setOverview((prev) =>
              prev
                ? {
                    ...prev,
                    target_repo: updated.active_repo,
                    default_branch: updated.default_branch,
                    repos_dir: updated.repos_dir,
                  }
                : prev,
            )
          } else {
            void reloadOverviewAndRepos()
          }
          setSelectedIssue(null)
          setInspectRunId(null)
          if (typeof ev.target_repo === 'string') {
            setBanner({
              kind: 'info',
              message: `Switched active repository to ${ev.target_repo}`,
            })
          }
          void loadBoardAndRuns(true)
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

        if (ev.active_run && typeof ev.active_run === 'object') {
          setRuntime((prev) =>
            prev
              ? {
                  ...prev,
                  worker_state: 'running',
                  last_error: null,
                  active_run: ev.active_run as RuntimeState['active_run'],
                }
              : prev,
          )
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
  }, [loadBoardAndRuns, reloadOverviewAndRepos])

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

  const handleRunUat = async (issueNumber: number) => {
    setBusyAction(true)
    setBanner(null)
    try {
      await api.runUat(issueNumber)
      setView('monitor')
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : `Failed to start Merge gate for #${issueNumber}`,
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

  const handleReposChanged = (updated: ReposPayload, switched: boolean) => {
    setReposData(updated)
    setOverview((prev) =>
      prev
        ? {
            ...prev,
            target_repo: updated.active_repo,
            default_branch: updated.default_branch,
            repos_dir: updated.repos_dir,
          }
        : prev,
    )
    if (switched) {
      setSelectedIssue(null)
      setInspectRunId(null)
      setBanner({
        kind: 'info',
        message: `Switched active repository to ${updated.active_repo}`,
      })
      void loadBoardAndRuns(true)
    }
  }

  const handleProfileChange = async (profile: string) => {
    if (profile === selectedProfile) return
    const previous = selectedProfile
    setSelectedProfile(profile)
    setBusyAction(true)
    setBanner(null)
    try {
      const updated = await api.selectProfile(profile)
      setOverview(updated)
      setSelectedProfile(updated.active_profile)
      if (updated.runtime?.daemon) {
        setRuntime((prev) =>
          prev ? { ...prev, daemon: updated.runtime.daemon } : prev,
        )
      }
      const primaryModel = updated.roles?.build?.model ?? updated.roles?.developer?.model
      setBanner({
        kind: 'info',
        message: `Switched active profile to ${updated.active_profile}${
          primaryModel ? ` (${primaryModel})` : ''
        }`,
      })
    } catch (err) {
      setSelectedProfile(previous)
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : `Failed to switch profile to ${profile}`,
      })
    } finally {
      setBusyAction(false)
    }
  }

  return (
    <div className="app-shell">
      <TopBar
        overview={overview}
        runtime={runtime}
        connected={connected}
        selectedProfile={selectedProfile}
        onProfileChange={handleProfileChange}
        onOpenRepoModal={() => {
          void api.listRepos().then(setReposData).catch(() => {})
          setRepoModalOpen(true)
        }}
        onOpenGitHubModal={() => {
          void api
            .getGitHubAuth(false)
            .then((auth) =>
              setOverview((prev) => (prev ? { ...prev, github_auth: auth } : prev)),
            )
            .catch(() => {})
          setGithubModalOpen(true)
        }}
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
              Cap:{' '}
              {overview.guardrails.max_rework_cycles > 0
                ? `${overview.guardrails.max_rework_cycles} rework`
                : `stagnation≤${overview.guardrails.max_stagnant_cycles ?? 3}`}
              {(overview.guardrails.max_wall_time_seconds ?? 0) > 0
                ? ` · ${Math.round((overview.guardrails.max_wall_time_seconds ?? 0) / 60)}m`
                : ''}{' '}
              · {(overview.guardrails.max_tokens_per_issue / 1000).toFixed(0)}k tok · $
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
                runScope={runScope}
                activeRepo={overview.target_repo}
                onRunScopeChange={setRunScope}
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
          externalUatDefaults={overview.external_uat}
          onClose={() => setSelectedIssue(null)}
          onSelectIssue={(num) => setSelectedIssue(num)}
          onRunIssue={handleRunIssue}
          onRunUat={handleRunUat}
          onDemoMergePr={handleDemoMergePr}
          onInspectRun={handleInspectRun}
        />
      )}

      {repoModalOpen && overview && (
        <RepoManagerModal
          reposData={reposData}
          demoMode={overview.demo_mode}
          workerBusy={runtime?.worker_state === 'running'}
          onClose={() => setRepoModalOpen(false)}
          onReposChanged={handleReposChanged}
        />
      )}

      {githubModalOpen && overview && (
        <GitHubAppModal
          authStatus={overview.github_auth ?? null}
          demoMode={overview.demo_mode}
          onClose={() => setGithubModalOpen(false)}
          onAuthChanged={(updated) => {
            setOverview((prev) => (prev ? { ...prev, github_auth: updated } : prev))
            void loadBoardAndRuns(true)
          }}
        />
      )}
    </div>
  )
}

export default App
