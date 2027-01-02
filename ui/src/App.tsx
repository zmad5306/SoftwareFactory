import {
  Activity,
  GitFork,
  History,
  KanbanSquare,
  LayoutDashboard,
  Pause,
  Play,
  ShieldCheck,
  Sparkles,
  X,
} from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  isAndroidApp,
  notifyAndroidBridgeReady,
  notifyAndroidHumanNeeded,
  notifyAndroidTheme,
  setAndroidSwipeRefreshEnabled,
} from './androidBridge'
import { api, type EventSubscription, subscribeEvents } from './api'
import { BoardView } from './components/BoardView'
import { DashboardView } from './components/DashboardView'
import { DependencyGraphView } from './components/DependencyGraphView'
import { GitHubAppModal } from './components/GitHubAppModal'
import { RefinementStudioView } from './components/RefinementStudioView'
import { IssueDrawer } from './components/IssueDrawer'
import { LimitsPopover } from './components/LimitsPopover'
import { LiveMonitorView } from './components/LiveMonitorView'
import { NotificationsModal } from './components/NotificationsModal'
import { RepoManagerModal } from './components/RepoManagerModal'
import { RunHistoryView } from './components/RunHistoryView'
import { CompactServerStatsStrip } from './components/ServerStatsPanel'
import { SkillsOnboardingModal } from './components/SkillsOnboardingModal'
import { SystemAuditView } from './components/SystemAuditView'
import { TopBar } from './components/TopBar'
import { HumanText } from './components/HumanText'
import { buildIterationSummary, formatStatusLabel } from './format'
import { reconcileActiveRuns } from './monitorState'
import {
  createHistoryNavigator,
  parseRouteFromLocation,
  routesEqual,
  type ActiveModal,
  type ActiveView,
  type AppRoute,
  type NavigateOptions,
} from './navigation'
import { createSseEventBatcher, type SseBatchFlush } from './sseBatcher'
import { SummaryProvider } from './summaryStore'
import {
  getActiveRuns,
  type ActiveRunState,
  type BoardPayload,
  type CompletedMonitorRun,
  type DaemonState,
  type FactoryPauseState,
  type GitHubAuthStatus,
  type RefinementActivity,
  type RefinementSessionSummary,
  type IssueThroughput,
  type NotificationItem,
  type NotificationSettings,
  type OverviewPayload,
  type ProvenanceSummary,
  type ReposPayload,
  type RunSummary,
  type RuntimeState,
  type SchedulerStatus,
  type SkillsStatusPayload,
  type StreamEvent,
  type SystemAuditActivity,
  type SystemAuditReport,
  type SystemStatsSnapshot,
} from './types'

interface BannerState {
  kind: 'error' | 'info' | 'warning' | 'urgent'
  message: string
  actionLabel?: string
  onAction?: () => void
}

function readInitialGitHubCallback(): {
  initialRoute: AppRoute
  banner: BannerState | null
  initialRepo: string | null
} {
  const params = new URLSearchParams(window.location.search)
  const initialRepo = params.get('repo')?.trim() || null

  const ghStatus = params.get('github_app')
  if (ghStatus === 'connected') {
    const slug = params.get('slug')
    return {
      initialRoute: parseRouteFromLocation(window.location.pathname, window.location.search, 'github'),
      banner: {
        kind: 'info',
        message: `Connected GitHub App${slug ? ` (${slug})` : ''}. Install it on your repositories to start running issues.`,
      },
      initialRepo,
    }
  }
  if (ghStatus === 'error') {
    return {
      initialRoute: parseRouteFromLocation(window.location.pathname, window.location.search, 'github'),
      banner: {
        kind: 'error',
        message: params.get('message') || 'GitHub App setup failed.',
      },
      initialRepo,
    }
  }
  return {
    initialRoute: parseRouteFromLocation(window.location.pathname, window.location.search, null),
    banner: null,
    initialRepo,
  }
}

const DEFAULT_PAGE_TITLE = 'VibeFab'
const BOARD_UPDATED_DEBOUNCE_MS = 1000
const SSE_BATCH_FLUSH_MS = 150

export function App() {
  const [initialCallback] = useState(readInitialGitHubCallback)
  const [navigator] = useState(() => createHistoryNavigator(initialCallback.initialRoute))
  const [route, setRoute] = useState<AppRoute>(initialCallback.initialRoute)
  const view = route.view
  const selectedIssue = route.issue
  const inspectRunId = route.runId
  const inspectEventId = route.eventId
  const refineSessionId = route.sessionId
  const selectedAuditId = route.auditId
  const repoModalOpen = route.modal === 'repos'
  const githubModalOpen = route.modal === 'github'
  const skillsModalOpen = route.modal === 'skills'
  const notificationsModalOpen = route.modal === 'notifications'

  const [overview, setOverview] = useState<OverviewPayload | null>(null)
  const [reposData, setReposData] = useState<ReposPayload | null>(null)
  const [skillsStatus, setSkillsStatus] = useState<SkillsStatusPayload | null>(null)
  const [notifications, setNotifications] = useState<NotificationItem[]>([])
  const [unreadNotifications, setUnreadNotifications] = useState<number>(0)
  const [browserNotifEnabled, setBrowserNotifEnabled] = useState<boolean>(() => {
    const saved = window.localStorage.getItem('sf-browser-notifications')
    if (saved === 'false') return false
    if (saved === 'true') return true
    return typeof window !== 'undefined' && 'Notification' in window && Notification.permission === 'granted'
  })
  const [runScope, setRunScope] = useState<'repo' | 'all'>('repo')
  const [board, setBoard] = useState<BoardPayload | null>(null)
  const [runtime, setRuntime] = useState<RuntimeState | null>(null)
  const [completedMonitorRuns, setCompletedMonitorRuns] = useState<
    Record<string, CompletedMonitorRun>
  >({})
  const [systemStats, setSystemStats] = useState<SystemStatsSnapshot | null>(null)
  const [refreshingSystemStats, setRefreshingSystemStats] = useState<boolean>(false)
  const [runs, setRuns] = useState<RunSummary[]>([])
  const [provenanceSummary, setProvenanceSummary] = useState<ProvenanceSummary | null>(null)
  const [throughputSummary, setThroughputSummary] = useState<IssueThroughput | null>(null)
  const [selectedProfile, setSelectedProfile] = useState<string>('local')
  const [connected, setConnected] = useState<boolean>(false)
  const [reconnectEpoch, setReconnectEpoch] = useState<number>(0)
  const [refreshing, setRefreshing] = useState<boolean>(false)
  const [busyAction, setBusyAction] = useState<boolean>(false)
  const [refineIssueNumber, setRefineIssueNumber] = useState<number | null>(null)
  const [liveRefineSessionsById, setLiveRefineSessionsById] = useState<
    Record<string, RefinementSessionSummary>
  >({})
  const [liveRefineActivitiesById, setLiveRefineActivitiesById] = useState<
    Record<string, RefinementActivity[]>
  >({})
  const [liveRefineStartedAtById, setLiveRefineStartedAtById] = useState<Record<string, number>>({})
  const [liveAuditsById, setLiveAuditsById] = useState<Record<string, SystemAuditReport>>({})
  const [liveAuditActivitiesById, setLiveAuditActivitiesById] = useState<
    Record<string, SystemAuditActivity[]>
  >({})
  const prevRefineStageByIdRef = useRef<Record<string, string | null>>({})
  const sseSubRef = useRef<EventSubscription | null>(null)
  const resyncInFlightRef = useRef<boolean>(false)
  const lastActiveRunResyncAtRef = useRef<number>(0)
  const boardFetchInFlightRef = useRef<boolean>(false)
  const boardPendingRefreshRef = useRef<{
    force: boolean
    scope?: 'repo' | 'all'
    silent: boolean
  } | null>(null)
  const boardDebounceTimerRef = useRef<number | null>(null)
  const overviewRef = useRef<OverviewPayload | null>(null)
  const boardRef = useRef<BoardPayload | null>(null)
  const connectedRef = useRef<boolean>(false)
  const selectedProfileRef = useRef<string>('local')
  const daemonRunningRef = useRef<boolean>(false)
  const [banner, setBanner] = useState<BannerState | null>(initialCallback.banner)
  const [dashboardRefreshTick, setDashboardRefreshTick] = useState(0)
  const [theme, setTheme] = useState<'light' | 'dark'>(() => {
    const saved = window.localStorage.getItem('sf-theme')
    return saved === 'dark' ? 'dark' : 'light'
  })

  const navigateRoute = useCallback(
    (partial: Partial<AppRoute>, opts?: NavigateOptions) => {
      navigator.navigate(partial, opts)
    },
    [navigator],
  )

  const navigateToView = useCallback(
    (nextView: ActiveView, extra?: Partial<AppRoute>, opts?: NavigateOptions) => {
      const replace = opts?.replace ?? navigator.isEphemeralModal()
      navigator.navigate(
        {
          view: nextView,
          issue: null,
          runId: null,
          eventId: null,
          sessionId: null,
          auditId: null,
          modal: null,
          ...extra,
        },
        { ...opts, replace },
      )
    },
    [navigator],
  )

  const openModal = useCallback(
    (modal: Exclude<ActiveModal, null>) => {
      navigator.openModal(modal)
    },
    [navigator],
  )

  const closeModal = useCallback(() => {
    navigator.closeModal()
  }, [navigator])

  const selectIssue = useCallback(
    (issueNumber: number | null) => {
      if (issueNumber === null) {
        navigator.navigate({ issue: null })
      } else {
        navigator.navigate(
          { issue: issueNumber, modal: null },
          { replace: navigator.isEphemeralModal() },
        )
      }
    },
    [navigator],
  )

  const browserNotifEnabledRef = useRef(browserNotifEnabled)
  useEffect(() => {
    browserNotifEnabledRef.current = browserNotifEnabled
  }, [browserNotifEnabled])

  const activeRepoRef = useRef<string>('')
  useEffect(() => {
    activeRepoRef.current = overview?.target_repo || ''
    overviewRef.current = overview
  }, [overview])

  useEffect(() => {
    boardRef.current = board
  }, [board])

  useEffect(() => {
    connectedRef.current = connected
  }, [connected])

  useEffect(() => {
    selectedProfileRef.current = selectedProfile
  }, [selectedProfile])

  const daemonRunning = runtime?.daemon.running ?? false
  useEffect(() => {
    daemonRunningRef.current = daemonRunning
  }, [daemonRunning])

  const pauseState = runtime?.pause ?? null
  const factoryPaused = Boolean(pauseState?.paused)
  const factoryPausedRef = useRef<boolean>(false)
  useEffect(() => {
    factoryPausedRef.current = factoryPaused
  }, [factoryPaused])

  useEffect(() => {
    document.title =
      unreadNotifications > 0 ? `(${unreadNotifications}) ${DEFAULT_PAGE_TITLE}` : DEFAULT_PAGE_TITLE
  }, [unreadNotifications])

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme)
    window.localStorage.setItem('sf-theme', theme)
    notifyAndroidTheme(theme)
  }, [theme])

  useEffect(() => {
    notifyAndroidBridgeReady()
  }, [])

  // Sync canonical route URL (stripping transient callback params) and subscribe to browser Back/Forward
  useEffect(() => {
    const unsubscribe = navigator.subscribe((next) => {
      setRoute((prev) => (routesEqual(prev, next) ? prev : next))
    })
    navigator.syncInitial(navigator.getRoute())
    return unsubscribe
  }, [navigator])

  useEffect(() => {
    setAndroidSwipeRefreshEnabled(
      view !== 'dag' &&
        selectedIssue === null &&
        !repoModalOpen &&
        !githubModalOpen &&
        !skillsModalOpen &&
        !notificationsModalOpen,
    )
  }, [view, selectedIssue, repoModalOpen, githubModalOpen, skillsModalOpen, notificationsModalOpen])

  useEffect(() => {
    const overlayOpen =
      githubModalOpen ||
      repoModalOpen ||
      skillsModalOpen ||
      notificationsModalOpen ||
      selectedIssue !== null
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
      if (route.modal !== null) {
        closeModal()
      } else if (selectedIssue !== null) {
        selectIssue(null)
      }
    }
    window.addEventListener('keydown', onKeyDown)

    return () => {
      html.style.overflow = prevHtmlOverflow
      body.style.overflow = prevBodyOverflow
      body.style.paddingRight = prevBodyPaddingRight
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [
    notificationsModalOpen,
    skillsModalOpen,
    githubModalOpen,
    repoModalOpen,
    selectedIssue,
    route.modal,
    closeModal,
    selectIssue,
  ])

  useEffect(() => {
    window.__sfHandleBack = () => navigator.handleBack()
    return () => {
      delete window.__sfHandleBack
    }
  }, [navigator])

  const loadNotifications = useCallback(async () => {
    try {
      const res = await api.listNotifications({ limit: 50, scope: 'all' })
      setNotifications(res.notifications)
      setUnreadNotifications(res.unread_count)
    } catch {
      // keep existing notifications if polling fails
    }
  }, [])

  const loadBoardAndRuns = useCallback(
    async (
      forceRefresh = false,
      scopeOverride?: 'repo' | 'all',
      opts?: { silent?: boolean },
    ): Promise<boolean> => {
      if (boardFetchInFlightRef.current) {
        const prev = boardPendingRefreshRef.current
        boardPendingRefreshRef.current = {
          force: Boolean(prev?.force || forceRefresh),
          scope: scopeOverride ?? prev?.scope,
          silent: prev ? prev.silent && Boolean(opts?.silent) : Boolean(opts?.silent),
        }
        return true
      }

      boardFetchInFlightRef.current = true
      const scope = scopeOverride ?? runScope
      if (!opts?.silent) {
        setRefreshing(true)
      }
      let ok = false
      try {
        const [boardRes, runsRes] = await Promise.all([
          api.getBoard(forceRefresh),
          api.listRuns(60, scope),
        ])
        setBoard(boardRes)
        setRuns(runsRes.runs)
        setProvenanceSummary(runsRes.provenance_summary ?? null)
        setThroughputSummary(runsRes.throughput_summary ?? null)
        setDashboardRefreshTick((tick) => tick + 1)
        ok = true
      } catch (err) {
        if (!opts?.silent) {
          setBanner({
            kind: 'error',
            message: err instanceof Error ? err.message : 'Failed to refresh board',
          })
        }
        ok = false
      } finally {
        boardFetchInFlightRef.current = false
        if (!opts?.silent) {
          setRefreshing(false)
        }
        const pending = boardPendingRefreshRef.current
        if (pending) {
          boardPendingRefreshRef.current = null
          void loadBoardAndRuns(pending.force, pending.scope, { silent: pending.silent })
        }
      }
      return ok
    },
    [runScope],
  )

  const clearDebouncedBoardRefresh = useCallback(() => {
    if (boardDebounceTimerRef.current !== null) {
      window.clearTimeout(boardDebounceTimerRef.current)
      boardDebounceTimerRef.current = null
    }
  }, [])

  const scheduleDebouncedBoardRefresh = useCallback(() => {
    if (boardDebounceTimerRef.current !== null) {
      return
    }
    boardDebounceTimerRef.current = window.setTimeout(() => {
      boardDebounceTimerRef.current = null
      void loadBoardAndRuns(false, undefined, { silent: true })
    }, BOARD_UPDATED_DEBOUNCE_MS)
  }, [loadBoardAndRuns])

  useEffect(() => {
    return () => {
      clearDebouncedBoardRefresh()
    }
  }, [clearDebouncedBoardRefresh])

  const loadSkillsStatus = useCallback(async (promptIfMissing = false) => {
    try {
      const next = await api.getSkillsStatus()
      setSkillsStatus(next)
      if (promptIfMissing && (!next.report.ready || !next.report.has_agents_md)) {
        setBanner({
          kind: 'info',
          message: `${next.repo_full_name}: ${next.summary_line}`,
          actionLabel: 'Open Onboarding Wizard',
          onAction: () => openModal('skills'),
        })
      }
    } catch {
      // ignore transient skills probe errors
    }
  }, [openModal])

  const reloadOverviewAndRepos = useCallback(
    async (opts?: { silent?: boolean }): Promise<boolean> => {
      try {
        const [ov, repos] = await Promise.all([api.getOverview(), api.listRepos()])
        setOverview(ov)
        setRuntime(ov.runtime)
        setSelectedProfile(ov.active_profile)
        setReposData(repos)
        if (typeof ov.runtime?.unread_notifications === 'number') {
          setUnreadNotifications(ov.runtime.unread_notifications)
        }
        void loadSkillsStatus(false)
        return true
      } catch (err) {
        if (!opts?.silent) {
          setBanner({
            kind: 'error',
            message: err instanceof Error ? err.message : 'Failed to load workspace overview',
          })
        }
        return false
      }
    },
    [loadSkillsStatus],
  )

  const resyncWorkspaceState = useCallback(async () => {
    if (resyncInFlightRef.current) return
    resyncInFlightRef.current = true
    try {
      const [overviewOk, boardOk] = await Promise.all([
        reloadOverviewAndRepos({ silent: true }),
        loadBoardAndRuns(false, undefined, { silent: true }),
        loadNotifications(),
      ])
      if (overviewOk && boardOk) {
        setBanner((prev) => (prev?.kind === 'error' ? null : prev))
        setReconnectEpoch((n) => n + 1)
      }
    } finally {
      resyncInFlightRef.current = false
    }
  }, [loadBoardAndRuns, loadNotifications, reloadOverviewAndRepos])

  const handleOpenIssueFromNotification = useCallback(
    async (issueNumber: number, targetRepo?: string | null, notificationId?: number | null) => {
      const validIssue = Number.isFinite(issueNumber) && issueNumber > 0 ? issueNumber : null
      if (notificationId != null) {
        void api
          .ackNotification(notificationId)
          .then((res) => {
            setUnreadNotifications(res.unread_count)
            setNotifications((prev) =>
              prev.map((n) => (n.id === notificationId ? res.notification : n)),
            )
          })
          .catch(() => {})
      }
      navigateToView('board', { issue: validIssue })
      if (
        targetRepo &&
        activeRepoRef.current &&
        targetRepo.toLowerCase() !== activeRepoRef.current.toLowerCase()
      ) {
        try {
          await api.selectRepo(targetRepo)
          await reloadOverviewAndRepos()
          await loadBoardAndRuns(true)
        } catch {
          // If repo switch fails (e.g. worker busy), still open issue if possible
        }
        navigateToView('board', { issue: validIssue }, { replace: true })
      }
    },
    [loadBoardAndRuns, navigateToView, reloadOverviewAndRepos],
  )

  // Expose deep-link opener for Android notifications tapping straight to an issue
  useEffect(() => {
    window.__sfOpenIssue = (
      issueNumber: number,
      targetRepo?: string | null,
      notificationId?: number | null,
    ) => {
      if (Number.isFinite(issueNumber) && issueNumber > 0) {
        void handleOpenIssueFromNotification(issueNumber, targetRepo, notificationId)
      } else {
        openModal('notifications')
        void loadNotifications()
      }
    }
    return () => {
      delete window.__sfOpenIssue
    }
  }, [handleOpenIssueFromNotification, loadNotifications, openModal])

  const refreshSystemStats = useCallback(async (force = true) => {
    setRefreshingSystemStats(true)
    try {
      const next = await api.getSystemStats(force)
      setSystemStats(next)
    } catch {
      // keep latest snapshot if telemetry poll fails transiently
    } finally {
      setRefreshingSystemStats(false)
    }
  }, [])

  // Initial load
  useEffect(() => {
    void reloadOverviewAndRepos()
    void loadNotifications()
    void api.getSystemStats(false).then(setSystemStats).catch(() => {})
  }, [reloadOverviewAndRepos, loadNotifications])

  // If launched with ?repo=...&issue=..., switch to that repo once overview loads
  const initialRepoHandledRef = useRef(false)
  useEffect(() => {
    if (
      initialRepoHandledRef.current ||
      !initialCallback.initialRepo ||
      !overview?.target_repo
    ) {
      return
    }
    initialRepoHandledRef.current = true
    if (initialCallback.initialRepo.toLowerCase() !== overview.target_repo.toLowerCase()) {
      void handleOpenIssueFromNotification(
        initialCallback.initialRoute.issue ?? 0,
        initialCallback.initialRepo,
        null,
      )
    }
  }, [
    initialCallback.initialRoute.issue,
    initialCallback.initialRepo,
    overview?.target_repo,
    handleOpenIssueFromNotification,
  ])

  // Load board & runs initially and whenever runScope changes
  useEffect(() => {
    void loadBoardAndRuns(false)
  }, [loadBoardAndRuns])

  const sseHandlersRef = useRef({
    clearDebouncedBoardRefresh,
    handleOpenIssueFromNotification,
    loadBoardAndRuns,
    loadNotifications,
    navigateRoute,
    openModal,
    reloadOverviewAndRepos,
    resyncWorkspaceState,
    scheduleDebouncedBoardRefresh,
  })
  useEffect(() => {
    sseHandlersRef.current = {
      clearDebouncedBoardRefresh,
      handleOpenIssueFromNotification,
      loadBoardAndRuns,
      loadNotifications,
      navigateRoute,
      openModal,
      reloadOverviewAndRepos,
      resyncWorkspaceState,
      scheduleDebouncedBoardRefresh,
    }
  }, [
    clearDebouncedBoardRefresh,
    handleOpenIssueFromNotification,
    loadBoardAndRuns,
    loadNotifications,
    navigateRoute,
    openModal,
    reloadOverviewAndRepos,
    resyncWorkspaceState,
    scheduleDebouncedBoardRefresh,
  ])

  // Real-time SSE subscription (batched high-frequency stream + sleep/wake resilient resync)
  useEffect(() => {
    const mergeActiveRuns = (
      existing: ActiveRunState[],
      updatesById: Record<string, ActiveRunState>,
    ): ActiveRunState[] => {
      const next = [...existing]
      for (const updated of Object.values(updatesById)) {
        const idx = next.findIndex(
          (r) =>
            (updated.run_id && r.run_id === updated.run_id) ||
            (!updated.run_id && r.issue_number === updated.issue_number),
        )
        if (idx >= 0) {
          next[idx] = updated
        } else {
          next.push(updated)
        }
      }
      return next
    }

    const flushBatch = (batch: SseBatchFlush) => {
      if (
        batch.logs.length > 0 ||
        batch.hasActiveRunUpdate ||
        batch.latestActiveRunIds !== null ||
        batch.latestSchedulerStatus !== null
      ) {
        let shouldRefreshBoard = false
        let shouldResyncMissingRuns = false
        setRuntime((prev) => {
          if (!prev) return prev
          const currentList = getActiveRuns(prev)
          const mergedRuns = batch.hasActiveRunUpdate
            ? mergeActiveRuns(currentList, batch.activeRunsById)
            : currentList
          let nextRuns = mergedRuns
          let runsReconciled = false
          if (batch.latestActiveRunIds !== null) {
            const reconciled = reconcileActiveRuns(mergedRuns, batch.latestActiveRunIds)
            if (reconciled.changed) {
              nextRuns = reconciled.nextRuns
              runsReconciled = true
              shouldRefreshBoard = true
            }
            if (reconciled.missingRunIds.length > 0) {
              shouldResyncMissingRuns = true
            }
          }

          if (
            batch.logs.length === 0 &&
            !batch.hasActiveRunUpdate &&
            batch.latestSchedulerStatus === null &&
            !runsReconciled
          ) {
            return prev
          }

          const nextLogs =
            batch.logs.length > 0
              ? [...prev.recent_logs, ...batch.logs].slice(-200)
              : prev.recent_logs
          const nextScheduler = batch.latestSchedulerStatus ?? prev.scheduler_status
          if (batch.hasActiveRunUpdate || runsReconciled) {
            const nextWorkerState =
              nextRuns.length > 0
                ? 'running'
                : runsReconciled
                  ? 'idle'
                  : prev.worker_state
            return {
              ...prev,
              worker_state: nextWorkerState,
              last_error: batch.hasActiveRunUpdate ? null : prev.last_error,
              active_runs: nextRuns,
              active_run: nextRuns[0] ?? (runsReconciled ? null : batch.latestActiveRun),
              scheduler_status: nextScheduler,
              recent_logs: nextLogs,
            }
          }
          return {
            ...prev,
            scheduler_status: nextScheduler,
            recent_logs: nextLogs,
          }
        })
        queueMicrotask(() => {
          if (shouldRefreshBoard) {
            sseHandlersRef.current.scheduleDebouncedBoardRefresh()
          }
          if (shouldResyncMissingRuns) {
            const now = Date.now()
            if (now - lastActiveRunResyncAtRef.current >= 3000) {
              lastActiveRunResyncAtRef.current = now
              void sseHandlersRef.current.resyncWorkspaceState()
            }
          }
        })
        if (batch.hasActiveRunUpdate) {
          const updatedIds = Object.keys(batch.activeRunsById)
          if (updatedIds.length > 0) {
            setCompletedMonitorRuns((prev) => {
              let changed = false
              const next = { ...prev }
              for (const rid of updatedIds) {
                if (rid in next) {
                  delete next[rid]
                  changed = true
                }
              }
              return changed ? next : prev
            })
          }
        }
      }

      if (batch.latestSystemStats) {
        setSystemStats(batch.latestSystemStats)
      }

      const refineEntries = Object.entries(batch.refinementEventsById)
      if (refineEntries.length > 0) {
        setLiveRefineActivitiesById((prev) => {
          const next = { ...prev }
          for (const [sid, additions] of refineEntries) {
            const existing = prev[sid] ?? []
            next[sid] = [...existing, ...additions].slice(-25)
          }
          return next
        })
        setLiveRefineStartedAtById((prev) => {
          let changed = false
          let next = prev
          const now = Date.now()
          for (const [sid] of refineEntries) {
            if (!(sid in next)) {
              if (!changed) {
                next = { ...prev }
                changed = true
              }
              next[sid] = now
            }
          }
          return next
        })
      }

      const auditEntries = Object.entries(batch.auditEventsById)
      if (auditEntries.length > 0) {
        setLiveAuditActivitiesById((prev) => {
          const next = { ...prev }
          for (const [aid, additions] of auditEntries) {
            const existing = prev[aid] ?? []
            next[aid] = [...existing, ...additions].slice(-150)
          }
          return next
        })
      }
    }

    const handleImmediateEvent = (ev: StreamEvent) => {
      const type = ev.type

      if (type === 'snapshot' && ev.runtime) {
        const rt = ev.runtime as RuntimeState
        const normalizedRuns = getActiveRuns(rt)
        setRuntime({
          ...rt,
          active_runs: normalizedRuns,
          active_run: normalizedRuns[0] ?? null,
        })
        if (typeof rt.unread_notifications === 'number') {
          setUnreadNotifications(rt.unread_notifications)
        }
        if (ev.system_stats && typeof ev.system_stats === 'object') {
          setSystemStats(ev.system_stats as SystemStatsSnapshot)
        }
        if (ev.resync === true) {
          sseHandlersRef.current.scheduleDebouncedBoardRefresh()
        }
        return
      }

      if (type === 'refinement_session_updated' && ev.session) {
        const sess = ev.session as RefinementSessionSummary
        const prevStage = prevRefineStageByIdRef.current[sess.id] ?? null
        const nextStage = sess.active_stage_running ?? null
        prevRefineStageByIdRef.current[sess.id] = nextStage

        setLiveRefineSessionsById((prev) => ({ ...prev, [sess.id]: sess }))
        if (nextStage && nextStage !== prevStage) {
          const startedAt = Date.now()
          setLiveRefineStartedAtById((prev) => ({ ...prev, [sess.id]: startedAt }))
          setLiveRefineActivitiesById((prev) => ({ ...prev, [sess.id]: [] }))
        } else if (!nextStage && prevStage) {
          setLiveRefineStartedAtById((prev) => {
            if (!(sess.id in prev)) return prev
            const next = { ...prev }
            delete next[sess.id]
            return next
          })
          setLiveRefineActivitiesById((prev) => {
            if (!(sess.id in prev)) return prev
            const next = { ...prev }
            delete next[sess.id]
            return next
          })
        }
        return
      }

      if (
        (type === 'system_audit_started' ||
          type === 'system_audit_completed' ||
          type === 'system_audit_failed' ||
          type === 'system_audit_updated') &&
        ev.audit
      ) {
        const auditReport = ev.audit as SystemAuditReport
        setLiveAuditsById((prev) => ({ ...prev, [auditReport.audit_id]: auditReport }))
        if (type === 'system_audit_started') {
          setLiveAuditActivitiesById((prev) => ({ ...prev, [auditReport.audit_id]: [] }))
        }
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

      if (type === 'factory_health_updated' && ev.factory_health) {
        const updatedHealth = ev.factory_health as OverviewPayload['factory_health']
        setOverview((prev) => (prev ? { ...prev, factory_health: updatedHealth } : prev))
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
        setOverview((prev) => (prev ? { ...prev, repos_dir: updated.repos_dir } : prev))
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
          void sseHandlersRef.current.reloadOverviewAndRepos()
        }
        prevRefineStageByIdRef.current = {}
        setLiveRefineSessionsById({})
        setLiveRefineActivitiesById({})
        setLiveRefineStartedAtById({})
        setLiveAuditsById({})
        setLiveAuditActivitiesById({})
        setCompletedMonitorRuns({})
        sseHandlersRef.current.navigateRoute(
          { issue: null, runId: null, eventId: null, sessionId: null, auditId: null },
          { replace: true, ephemeralModal: navigator.isEphemeralModal() },
        )
        if (typeof ev.target_repo === 'string') {
          setBanner({
            kind: 'info',
            message: `Switched repository to ${ev.target_repo}`,
          })
        }
        sseHandlersRef.current.clearDebouncedBoardRefresh()
        void sseHandlersRef.current.loadBoardAndRuns(true)
        return
      }

      if (type === 'board_updated') {
        sseHandlersRef.current.scheduleDebouncedBoardRefresh()
        return
      }

      if (type === 'worker_state') {
        const authoritativeIds = Array.isArray(ev.active_run_ids)
          ? ev.active_run_ids.filter((id): id is string => typeof id === 'string')
          : null
        let shouldRefreshBoard = false
        let shouldResyncMissingRuns = false
        setRuntime((prev) => {
          if (!prev) return prev
          const nextWorkerState = ev.worker_state as 'idle' | 'running'
          const nextMaxParallel =
            typeof ev.max_parallel_issues === 'number'
              ? ev.max_parallel_issues
              : prev.max_parallel_issues
          const nextScheduler =
            'scheduler_status' in ev
              ? ev.scheduler_status && typeof ev.scheduler_status === 'object'
                ? (ev.scheduler_status as SchedulerStatus)
                : null
              : prev.scheduler_status
          const nextPause =
            'pause' in ev && ev.pause && typeof ev.pause === 'object'
              ? (ev.pause as FactoryPauseState)
              : prev.pause
          const currentList = getActiveRuns(prev)
          let nextRuns = currentList
          if (authoritativeIds !== null) {
            const reconciled = reconcileActiveRuns(currentList, authoritativeIds)
            if (reconciled.changed) {
              nextRuns = reconciled.nextRuns
              shouldRefreshBoard = true
            }
            if (reconciled.missingRunIds.length > 0) {
              shouldResyncMissingRuns = true
            }
          } else if (nextWorkerState === 'idle' && ev.active_runs_count === 0 && currentList.length > 0) {
            nextRuns = []
            shouldRefreshBoard = true
          }
          return {
            ...prev,
            worker_state: nextWorkerState,
            active_runs: nextRuns,
            active_run: nextRuns[0] ?? null,
            pause: nextPause,
            max_parallel_issues: nextMaxParallel,
            scheduler_status: nextScheduler,
          }
        })
        queueMicrotask(() => {
          if (shouldRefreshBoard) {
            sseHandlersRef.current.scheduleDebouncedBoardRefresh()
          }
          if (shouldResyncMissingRuns) {
            const now = Date.now()
            if (now - lastActiveRunResyncAtRef.current >= 3000) {
              lastActiveRunResyncAtRef.current = now
              void sseHandlersRef.current.resyncWorkspaceState()
            }
          }
        })
        return
      }

      if (type === 'factory_pause_state' && ev.pause && typeof ev.pause === 'object') {
        const nextPause = ev.pause as FactoryPauseState
        setRuntime((prev) => (prev ? { ...prev, pause: nextPause } : prev))
        return
      }

      if (type === 'daemon_state' && ev.daemon) {
        const nextDaemon = ev.daemon as DaemonState
        setRuntime((prev) =>
          prev
            ? {
                ...prev,
                daemon: nextDaemon,
                scheduler_status: nextDaemon.running ? prev.scheduler_status : null,
              }
            : prev,
        )
        return
      }

      if (type === 'notification' && ev.notification && typeof ev.notification === 'object') {
        const notif = ev.notification as NotificationItem
        setNotifications((prev) => [notif, ...prev.filter((n) => n.id !== notif.id)].slice(0, 60))
        if (typeof ev.unread_count === 'number') {
          setUnreadNotifications(ev.unread_count)
        } else {
          setUnreadNotifications((c) => c + 1)
        }
        setBanner({
          kind: notif.severity === 'urgent' ? 'urgent' : 'info',
          message: `${notif.title} — ${notif.message}`,
          actionLabel: notif.issue_number !== null ? `View #${notif.issue_number}` : 'Open alerts',
          onAction: () => {
            if (notif.issue_number !== null) {
              void sseHandlersRef.current.handleOpenIssueFromNotification(
                notif.issue_number,
                notif.target_repo,
                notif.id,
              )
            } else {
              sseHandlersRef.current.openModal('notifications')
            }
          },
        })

        if (isAndroidApp()) {
          notifyAndroidHumanNeeded({
            id: notif.id,
            title: notif.title,
            message: notif.message,
            issueNumber: notif.issue_number,
            targetRepo: notif.target_repo,
            kind: notif.kind,
          })
        } else if (
          browserNotifEnabledRef.current &&
          typeof window !== 'undefined' &&
          'Notification' in window &&
          Notification.permission === 'granted'
        ) {
          try {
            const browserNotif = new Notification(notif.title, {
              body: notif.message,
              tag: `sf-alert-${notif.id}`,
            })
            browserNotif.onclick = () => {
              window.focus()
              if (notif.issue_number !== null) {
                void sseHandlersRef.current.handleOpenIssueFromNotification(
                  notif.issue_number,
                  notif.target_repo,
                  notif.id,
                )
              } else {
                sseHandlersRef.current.openModal('notifications')
              }
              browserNotif.close()
            }
          } catch {
            // Ignore browser notification errors in restricted contexts
          }
        }
        return
      }

      if (type === 'notifications_updated') {
        if (typeof ev.unread_count === 'number') {
          setUnreadNotifications(ev.unread_count)
        }
        void sseHandlersRef.current.loadNotifications()
        return
      }

      if (type === 'notification_settings_updated' && ev.notifications) {
        const updatedSettings = ev.notifications as NotificationSettings
        setOverview((prev) => (prev ? { ...prev, notifications: updatedSettings } : prev))
        return
      }

      if (type === 'run_finished') {
        const summary = ev.summary as RunSummary | undefined
        const finishedRunId =
          (typeof ev.run_id === 'string' && ev.run_id.trim()) || summary?.run_id || ''
        const finishedIssueNum =
          typeof ev.issue_number === 'number'
            ? ev.issue_number
            : typeof summary?.issue_number === 'number'
              ? summary.issue_number
              : null
        const finishedAt = summary?.finished_at || new Date().toISOString()

        setRuntime((prev) => {
          if (!prev) return prev
          const currentList = getActiveRuns(prev)
          const matched = currentList.find(
            (r) =>
              (finishedRunId && r.run_id === finishedRunId) ||
              (!finishedRunId && finishedIssueNum !== null && r.issue_number === finishedIssueNum),
          )
          if (matched) {
            const retainedId = matched.run_id || finishedRunId
            if (retainedId) {
              setCompletedMonitorRuns((prevCompleted) => ({
                ...prevCompleted,
                [retainedId]: {
                  run_id: retainedId,
                  run: matched,
                  summary,
                  finished_at: finishedAt,
                },
              }))
            }
          }
          const remaining = finishedRunId
            ? currentList.filter((r) => r.run_id !== finishedRunId)
            : finishedIssueNum !== null
              ? currentList.filter((r) => r.issue_number !== finishedIssueNum)
              : []
          return {
            ...prev,
            worker_state: remaining.length > 0 ? 'running' : 'idle',
            active_runs: remaining,
            active_run: remaining[0] ?? null,
            last_run: summary || prev.last_run,
          }
        })
        if (summary && summary.final_status !== 'status:needs-human') {
          const isWarnOutcome =
            summary.final_status === 'status:changes-requested' ||
            summary.final_status === 'status:blocked' ||
            summary.final_status === 'status:needs-rescope'
          const rawReason = (summary.reason || '').replace(/\s+/g, ' ').trim()
          const shortReason =
            rawReason.length > 220 ? `${rawReason.slice(0, 219).replace(/\s+\S*$/, '')}…` : rawReason
          const headline = `Finished #${summary.issue_number}: ${formatStatusLabel(summary.final_status)}${
            summary.pr_number ? ` (PR #${summary.pr_number})` : ''
          }`
          setBanner({
            kind: isWarnOutcome ? 'warning' : 'info',
            message: isWarnOutcome && shortReason ? `${headline} — ${shortReason}` : headline,
            actionLabel: isWarnOutcome ? 'View run' : undefined,
            onAction: isWarnOutcome
              ? () => {
                  navigateToView('history', { runId: summary.run_id, eventId: null })
                }
              : undefined,
          })
        }
        sseHandlersRef.current.scheduleDebouncedBoardRefresh()
        return
      }

      if (type === 'run_error') {
        const errMsg = String(ev.error || 'Run failed')
        const erroredRunId = typeof ev.run_id === 'string' && ev.run_id.trim() ? ev.run_id.trim() : ''
        const erroredIssueNum = typeof ev.issue_number === 'number' ? ev.issue_number : null
        const finishedAt = new Date().toISOString()

        setBanner({ kind: 'error', message: errMsg })
        setRuntime((prev) => {
          if (!prev) return prev
          const currentList = getActiveRuns(prev)
          const matched = currentList.find(
            (r) =>
              (erroredRunId && r.run_id === erroredRunId) ||
              (!erroredRunId && erroredIssueNum !== null && r.issue_number === erroredIssueNum),
          )
          if (matched && (matched.run_id || erroredRunId)) {
            const retainedId = matched.run_id || erroredRunId
            setCompletedMonitorRuns((prevCompleted) => ({
              ...prevCompleted,
              [retainedId]: {
                run_id: retainedId,
                run: matched,
                error: errMsg,
                finished_at: finishedAt,
              },
            }))
          }
          const remaining = erroredRunId
            ? currentList.filter((r) => r.run_id !== erroredRunId)
            : erroredIssueNum !== null
              ? currentList.filter((r) => r.issue_number !== erroredIssueNum)
              : []
          return {
            ...prev,
            worker_state: remaining.length > 0 ? 'running' : 'idle',
            active_runs: remaining,
            active_run: remaining[0] ?? null,
            last_error: errMsg,
          }
        })
      }
    }

    const batcher = createSseEventBatcher({
      flushIntervalMs: SSE_BATCH_FLUSH_MS,
      onFlushBatch: flushBatch,
      onImmediateEvent: handleImmediateEvent,
    })

    const subscription = subscribeEvents(
      (ev: StreamEvent) => {
        batcher.push(ev)
      },
      (nextConnected: boolean) => {
        setConnected(nextConnected)
        if (nextConnected && (!overviewRef.current || !boardRef.current)) {
          void sseHandlersRef.current.resyncWorkspaceState()
        }
      },
      () => {
        void sseHandlersRef.current.resyncWorkspaceState()
      },
    )
    sseSubRef.current = subscription
    return () => {
      batcher.dispose()
      sseSubRef.current = null
      subscription.unsubscribe()
    }
  }, [navigator])

  const handleRunNext = useCallback(async () => {
    setBusyAction(true)
    setBanner(null)
    try {
      await api.runNext(selectedProfileRef.current)
      navigateToView('monitor')
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to start next issue',
      })
    } finally {
      setBusyAction(false)
    }
  }, [navigateToView])

  const handleRunIssue = useCallback(
    async (issueNumber: number, forceRework: boolean) => {
      setBusyAction(true)
      setBanner(null)
      try {
        await api.runIssue(issueNumber, forceRework, selectedProfileRef.current)
        navigateToView('monitor')
      } catch (err) {
        setBanner({
          kind: 'error',
          message: err instanceof Error ? err.message : `Failed to run issue #${issueNumber}`,
        })
      } finally {
        setBusyAction(false)
      }
    },
    [navigateToView],
  )

  const handleMarkIssueReady = useCallback(
    async (issueNumber: number) => {
      setBanner(null)
      try {
        const updated = await api.markIssueReady(issueNumber)
        setBanner({
          kind: 'info',
          message: `Marked issue #${issueNumber} as status:ready.`,
        })
        void loadBoardAndRuns(true)
        return updated
      } catch (err) {
        setBanner({
          kind: 'error',
          message:
            err instanceof Error ? err.message : `Failed to mark issue #${issueNumber} ready`,
        })
        return null
      }
    },
    [loadBoardAndRuns],
  )

  const handleClearRefineIssue = useCallback(() => {
    setRefineIssueNumber(null)
  }, [])

  const handleSelectRefineSession = useCallback(
    (sessionId: string | null, opts?: NavigateOptions) => {
      navigateRoute({ view: 'refine', sessionId }, opts)
    },
    [navigateRoute],
  )

  const handleSelectAudit = useCallback(
    (auditId: string | null) => {
      navigateRoute({ view: 'audit', auditId })
    },
    [navigateRoute],
  )

  const handleSelectRun = useCallback(
    (runId: string | null, eventId?: number | null) => {
      navigateRoute({ view: 'history', runId, eventId: eventId ?? null })
    },
    [navigateRoute],
  )

  const handleOpenRefinementSession = useCallback(
    (sessionId: string) => {
      navigateToView('refine', { sessionId })
    },
    [navigateToView],
  )

  const handleNavigateBoardFromRefine = useCallback(() => {
    void loadBoardAndRuns(true)
    navigateToView('board')
  }, [loadBoardAndRuns, navigateToView])

  const handleRunIssueFromRefine = useCallback(
    (issueNum: number, rework?: boolean) => {
      void handleRunIssue(issueNum, Boolean(rework))
    },
    [handleRunIssue],
  )

  const handleRefineSessionDeleted = useCallback((sessionId: string) => {
    delete prevRefineStageByIdRef.current[sessionId]
    setLiveRefineSessionsById((prev) => {
      if (!(sessionId in prev)) return prev
      const next = { ...prev }
      delete next[sessionId]
      return next
    })
    setLiveRefineActivitiesById((prev) => {
      if (!(sessionId in prev)) return prev
      const next = { ...prev }
      delete next[sessionId]
      return next
    })
    setLiveRefineStartedAtById((prev) => {
      if (!(sessionId in prev)) return prev
      const next = { ...prev }
      delete next[sessionId]
      return next
    })
  }, [])

  const handleRunUat = useCallback(
    async (issueNumber: number) => {
      setBusyAction(true)
      setBanner(null)
      try {
        await api.runUat(issueNumber)
        navigateToView('monitor')
      } catch (err) {
        setBanner({
          kind: 'error',
          message: err instanceof Error ? err.message : `Failed to start merge gate for #${issueNumber}`,
        })
      } finally {
        setBusyAction(false)
      }
    },
    [navigateToView],
  )

  const handleResolveBlock = useCallback(
    async (issueNumber: number) => {
      setBusyAction(true)
      setBanner(null)
      try {
        await api.resolveBlock(issueNumber)
        navigateToView('monitor')
      } catch (err) {
        setBanner({
          kind: 'error',
          message:
            err instanceof Error
              ? err.message
              : `Failed to start Frontier block resolver for #${issueNumber}`,
        })
      } finally {
        setBusyAction(false)
      }
    },
    [navigateToView],
  )

  const handleToggleDaemon = useCallback(async () => {
    setBusyAction(true)
    setBanner(null)
    try {
      if (daemonRunningRef.current) {
        await api.stopDaemon()
      } else {
        await api.startDaemon(overviewRef.current?.poll_interval_seconds, selectedProfileRef.current)
      }
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to toggle daemon',
      })
    } finally {
      setBusyAction(false)
    }
  }, [])

  const handleTogglePause = useCallback(async () => {
    setBusyAction(true)
    setBanner(null)
    try {
      const nextPause = factoryPausedRef.current
        ? await api.resumeFactory()
        : await api.pauseFactory()
      setRuntime((prev) => (prev ? { ...prev, pause: nextPause } : prev))
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to toggle factory pause',
      })
    } finally {
      setBusyAction(false)
    }
  }, [])

  const handleDemoMergePr = useCallback(
    async (issueNumber: number) => {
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
    },
    [loadBoardAndRuns],
  )

  const handleInspectRun = useCallback(
    (runId: string, eventId?: number | null) => {
      navigateToView('history', { runId, eventId: eventId ?? null })
    },
    [navigateToView],
  )

  const handleReposChanged = useCallback(
    (updated: ReposPayload, switched: boolean) => {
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
        prevRefineStageByIdRef.current = {}
        setLiveRefineSessionsById({})
        setLiveRefineActivitiesById({})
        setLiveRefineStartedAtById({})
        navigateRoute(
          { issue: null, runId: null, eventId: null, sessionId: null, auditId: null },
          { replace: true, ephemeralModal: navigator.isEphemeralModal() },
        )
        setBanner({
          kind: 'info',
          message: `Switched repository to ${updated.active_repo}`,
        })
        clearDebouncedBoardRefresh()
        void loadBoardAndRuns(true)
        void loadSkillsStatus(true)
      }
    },
    [clearDebouncedBoardRefresh, loadBoardAndRuns, loadSkillsStatus, navigateRoute, navigator],
  )

  const handleProfileChange = useCallback(async (profile: string) => {
    if (profile === selectedProfileRef.current) return
    const previous = selectedProfileRef.current
    setSelectedProfile(profile)
    setBusyAction(true)
    setBanner(null)
    try {
      const updated = await api.selectProfile(profile)
      setOverview(updated)
      setSelectedProfile(updated.active_profile)
      if (updated.runtime?.daemon) {
        setRuntime((prev) => (prev ? { ...prev, daemon: updated.runtime.daemon } : prev))
      }
      const primaryModel = updated.roles?.build?.model ?? updated.roles?.developer?.model
      setBanner({
        kind: 'info',
        message: `Switched profile to ${updated.active_profile}${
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
  }, [])

  const handleOpenRepoModal = useCallback(() => {
    void api.listRepos().then(setReposData).catch(() => {})
    openModal('repos')
  }, [openModal])

  const handleOpenGitHubModal = useCallback(() => {
    void api
      .getGitHubAuth(false)
      .then((auth) => setOverview((prev) => (prev ? { ...prev, github_auth: auth } : prev)))
      .catch(() => {})
    openModal('github')
  }, [openModal])

  const handleOpenSkillsModal = useCallback(() => {
    void loadSkillsStatus(false)
    openModal('skills')
  }, [loadSkillsStatus, openModal])

  const handleOpenAudit = useCallback(() => navigateToView('audit'), [navigateToView])
  const handleOpenBoard = useCallback(() => navigateToView('board'), [navigateToView])
  const handleOpenHistory = useCallback(() => navigateToView('history'), [navigateToView])
  const handleOpenMonitor = useCallback(() => navigateToView('monitor'), [navigateToView])
  const handleOpenServerTelemetry = useCallback(() => {
    navigateToView('monitor')
    window.requestAnimationFrame(() => {
      document
        .getElementById('server-telemetry-panel')
        ?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    })
  }, [navigateToView])

  const handleReconnect = useCallback(() => {
    sseSubRef.current?.reconnectNow('manual')
  }, [])

  const handleOpenNotifications = useCallback(() => {
    void loadNotifications()
    void api
      .getNotificationSettings()
      .then((ns) => setOverview((prev) => (prev ? { ...prev, notifications: ns } : prev)))
      .catch(() => {})
    openModal('notifications')
  }, [loadNotifications, openModal])

  const handleManualRefresh = useCallback(() => {
    if (!connectedRef.current) {
      sseSubRef.current?.reconnectNow('manual-refresh')
    }
    if (!overviewRef.current) {
      void reloadOverviewAndRepos()
    }
    clearDebouncedBoardRefresh()
    void loadBoardAndRuns(true)
    void loadNotifications()
  }, [clearDebouncedBoardRefresh, loadBoardAndRuns, loadNotifications, reloadOverviewAndRepos])

  const handleToggleTheme = useCallback(() => {
    setTheme((t) => (t === 'light' ? 'dark' : 'light'))
  }, [])

  const handleRefreshSystemStats = useCallback(() => {
    void refreshSystemStats(true)
  }, [refreshSystemStats])

  const handleToggleBrowserNotifications = async (enable: boolean) => {
    if (!enable) {
      setBrowserNotifEnabled(false)
      window.localStorage.setItem('sf-browser-notifications', 'false')
      return
    }
    if (typeof window === 'undefined' || !('Notification' in window)) {
      throw new Error('Browser notifications are not supported in this browser.')
    }
    let perm = Notification.permission
    if (perm === 'default') {
      perm = await Notification.requestPermission()
    }
    if (perm !== 'granted') {
      setBrowserNotifEnabled(false)
      window.localStorage.setItem('sf-browser-notifications', 'false')
      throw new Error('Notification permission was not granted by the browser.')
    }
    setBrowserNotifEnabled(true)
    window.localStorage.setItem('sf-browser-notifications', 'true')
  }

  const handleAckNotification = async (notificationId: number) => {
    const res = await api.ackNotification(notificationId)
    setUnreadNotifications(res.unread_count)
    setNotifications((prev) =>
      prev.map((n) => (n.id === notificationId ? res.notification : n)),
    )
  }

  const handleAckAll = async () => {
    const res = await api.ackAllNotifications('all')
    setUnreadNotifications(res.unread_count)
    setNotifications((prev) => prev.map((n) => ({ ...n, acknowledged: true })))
  }

  const activeRuns = useMemo(() => getActiveRuns(runtime), [runtime])
  const maxParallelIssues = Math.max(1, runtime?.max_parallel_issues ?? 1)
  const workerBusy = activeRuns.length > 0 || runtime?.worker_state === 'running'
  const atCapacity = activeRuns.length >= maxParallelIssues
  const primaryActiveRun = activeRuns[0] ?? runtime?.active_run ?? null
  const activeRunIssueNumber = primaryActiveRun?.issue_number ?? null
  const activeRunsByIssue = useMemo(() => {
    const map: Record<number, string> = {}
    for (const r of activeRuns) {
      if (typeof r.issue_number === 'number' && r.run_id) {
        map[r.issue_number] = r.run_id
      }
    }
    return map
  }, [activeRuns])

  const monitorSelectedRunId = view === 'monitor' ? route.runId : null

  const handleSelectMonitorTab = useCallback(
    (tab: 'summary' | string) => {
      navigateRoute(
        {
          view: 'monitor',
          runId: tab === 'summary' ? null : tab,
        },
        { replace: false },
      )
    },
    [navigateRoute],
  )

  const handleOpenRunInMonitor = useCallback(
    (runId: string) => {
      navigateToView('monitor', { runId })
    },
    [navigateToView],
  )

  const handleDismissCompletedRun = useCallback(
    (runId: string) => {
      setCompletedMonitorRuns((prev) => {
        if (!(runId in prev)) return prev
        const next = { ...prev }
        delete next[runId]
        return next
      })
      if (view === 'monitor' && route.runId === runId) {
        navigateRoute({ view: 'monitor', runId: null }, { replace: true })
      }
    },
    [view, route.runId, navigateRoute],
  )

  const handlePauseRun = useCallback(async (runId: string) => {
    try {
      const res = await api.pauseRun(runId)
      setRuntime((prev) => (prev ? { ...prev, pause: res.pause } : prev))
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to pause run',
      })
    }
  }, [])

  const handleResumeRun = useCallback(async (runId: string) => {
    try {
      const res = await api.resumeRun(runId)
      setRuntime((prev) => (prev ? { ...prev, pause: res.pause } : prev))
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to resume run',
      })
    }
  }, [])

  const handleCancelRun = useCallback(async (runId: string) => {
    try {
      await api.cancelRun(runId)
      setBanner({
        kind: 'warning',
        message: `Cancellation requested for run ${runId}. It will stop at the next safe checkpoint.`,
      })
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to cancel run',
      })
    }
  }, [])

  const activeParentStory = useMemo(() => {
    if (activeRunIssueNumber == null || !board) return null
    const activeCard = board.issues.find((i) => i.number === activeRunIssueNumber)
    const parentNum = activeCard?.split_from ?? runtime?.active_run?.split_from ?? null
    if (parentNum == null) return null
    const parent = board.issues.find((i) => i.number === parentNum)
    if (!parent) return null
    return {
      number: parent.number,
      title: parent.title,
      done: parent.sub_issue_progress?.done,
      total: parent.sub_issue_progress?.total,
    }
  }, [activeRunIssueNumber, board, runtime?.active_run?.split_from])

  const activeRunSummary = useMemo(() => {
    const active = runtime?.active_run
    if (!active) return null
    const activeCard = board?.issues.find((i) => i.number === active.issue_number) ?? null
    const priorRuns = runs.filter(
      (r) => r.issue_number === active.issue_number && r.run_id !== active.run_id,
    ).length
    return buildIterationSummary(active, {
      splitFrom: activeCard?.split_from ?? activeParentStory?.number ?? null,
      isParentAcceptanceFollowup: activeCard?.is_parent_acceptance_followup,
      priorRunCount: priorRuns,
    }).sentence
  }, [runtime?.active_run, board, runs, activeParentStory?.number])

  const runningRefineCount = useMemo(() => {
    const targetRepo = overview?.target_repo
    let count = 0
    for (const s of Object.values(liveRefineSessionsById)) {
      if (s.active_stage_running && (!targetRepo || s.repo_full_name === targetRepo)) {
        count += 1
      }
    }
    return count
  }, [liveRefineSessionsById, overview?.target_repo])

  const hasRunningAudit = useMemo(() => {
    const targetRepo = overview?.target_repo
    return Object.values(liveAuditsById).some(
      (a) => a.status === 'running' && (!targetRepo || a.target_repo === targetRepo),
    )
  }, [liveAuditsById, overview?.target_repo])

  return (
    <SummaryProvider
      workerBusy={workerBusy || factoryPaused}
      summarizerStatus={overview?.summarizer ?? null}
    >
    <div className="app-shell">
      <TopBar
        overview={overview}
        workerBusy={workerBusy}
        daemonRunning={daemonRunning}
        pauseState={pauseState}
        activeRuns={activeRuns}
        maxParallelIssues={maxParallelIssues}
        activeRunIssueNumber={activeRunIssueNumber}
        activeRunStage={primaryActiveRun?.current_stage ?? null}
        activeRunTitle={primaryActiveRun?.issue_title ?? null}
        activeRunParentIssueNumber={activeParentStory?.number ?? null}
        activeRunParentTitle={activeParentStory?.title ?? null}
        activeRunSummary={activeRunSummary}
        skillsStatus={skillsStatus}
        connected={connected}
        selectedProfile={selectedProfile}
        onProfileChange={handleProfileChange}
        onOpenRepoModal={handleOpenRepoModal}
        onOpenGitHubModal={handleOpenGitHubModal}
        onOpenSkillsModal={handleOpenSkillsModal}
        onOpenAudit={handleOpenAudit}
        onOpenMonitor={handleOpenMonitor}
        onReconnect={handleReconnect}
        onOpenNotifications={handleOpenNotifications}
        unreadNotifications={unreadNotifications}
        onRunNext={handleRunNext}
        onToggleDaemon={handleToggleDaemon}
        onTogglePause={handleTogglePause}
        onRefresh={handleManualRefresh}
        refreshing={refreshing}
        busyAction={busyAction}
        theme={theme}
        onToggleTheme={handleToggleTheme}
      />

      {/* Primary View Navigation */}
      <nav className="subnav" aria-label="Dashboard views">
        <div className="nav-tabs">
          <button
            id="nav-tab-dashboard"
            type="button"
            className={`nav-tab ${view === 'dashboard' ? 'active' : ''}`}
            onClick={() => navigateToView('dashboard')}
          >
            <LayoutDashboard size={15} />
            <span>Dashboard</span>
          </button>

          <button
            id="nav-tab-refine"
            type="button"
            className={`nav-tab ${view === 'refine' ? 'active' : ''}`}
            onClick={() => navigateToView('refine')}
          >
            <Sparkles size={15} />
            <span>Intake</span>
            {runningRefineCount > 0 && (
              <>
                <span className="conn-dot running" />
                {runningRefineCount > 1 && <span className="tab-count">{runningRefineCount}</span>}
              </>
            )}
          </button>

          <button
            id="nav-tab-audit"
            type="button"
            className={`nav-tab ${view === 'audit' ? 'active' : ''}`}
            onClick={() => navigateToView('audit')}
          >
            <ShieldCheck size={15} />
            <span>Audit</span>
            {hasRunningAudit && <span className="conn-dot running" />}
            {(overview?.factory_health?.alerts?.length ?? 0) > 0 && (
              <span
                className="tab-count alert"
                title={`${overview?.factory_health?.alerts?.length} Factory Health alert(s)`}
              >
                {overview?.factory_health?.alerts?.length}
              </span>
            )}
          </button>

          <button
            id="nav-tab-board"
            type="button"
            className={`nav-tab ${view === 'board' ? 'active' : ''}`}
            onClick={() => navigateToView('board')}
          >
            <KanbanSquare size={15} />
            <span>Board</span>
            {board && <span className="tab-count">{board.totals.open_issues}</span>}
          </button>

          <button
            id="nav-tab-dag"
            type="button"
            className={`nav-tab ${view === 'dag' ? 'active' : ''}`}
            onClick={() => navigateToView('dag')}
          >
            <GitFork size={15} />
            <span>Dependencies</span>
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
            onClick={() => navigateToView('monitor')}
          >
            <Activity size={15} />
            <span>Live monitor</span>
            {activeRuns.length > 0 && (
              <>
                <span className={`conn-dot ${factoryPaused ? 'paused' : 'running'}`} />
                {activeRuns.length > 1 && <span className="tab-count">{activeRuns.length}</span>}
              </>
            )}
          </button>

          <button
            id="nav-tab-history"
            type="button"
            className={`nav-tab ${view === 'history' ? 'active' : ''}`}
            onClick={() => navigateToView('history')}
          >
            <History size={15} />
            <span>Run history</span>
            <span className="tab-count">{runs.length}</span>
          </button>
        </div>

        <div className="subnav-meta">
          <CompactServerStatsStrip stats={systemStats} onOpenMonitor={handleOpenServerTelemetry} />
          {overview && <LimitsPopover guardrails={overview.guardrails} />}
        </div>
      </nav>

      <main className="main-content">
        {factoryPaused && pauseState && (
          <div
            id="factory-pause-banner"
            className={`factory-pause-banner ${
              pauseState.state === 'pausing' ? 'is-pausing' : 'is-paused'
            }`}
            role="status"
            aria-live="polite"
          >
            <div className="factory-pause-banner-body">
              <Pause size={15} className="factory-pause-banner-icon" aria-hidden="true" />
              <div className="factory-pause-banner-text">
                <strong>
                  {pauseState.state === 'pausing'
                    ? `Pausing factory (${pauseState.paused_count}/${pauseState.active_count} paused)`
                    : 'Factory paused'}
                </strong>
                <span>
                  {pauseState.state === 'pausing'
                    ? `New work is paused. Waiting for ${pauseState.in_flight_count} active ${
                        pauseState.in_flight_count === 1 ? 'run' : 'runs'
                      } to finish the current turn/command before parking — no context or progress will be lost.`
                    : pauseState.active_count > 0
                      ? `${pauseState.active_count} active ${
                          pauseState.active_count === 1 ? 'run is' : 'runs are'
                        } parked cleanly with full context preserved. No new work will be started${
                          daemonRunning ? ' (daemon paused)' : ''
                        }.`
                      : `No new work will be started or dispatched${
                          daemonRunning ? ' (daemon paused)' : ''
                        }.`}
                </span>
              </div>
            </div>
            <div className="factory-pause-banner-actions">
              <button
                id="btn-banner-resume"
                type="button"
                className="btn btn-sm btn-pause-active"
                onClick={handleTogglePause}
                disabled={busyAction}
              >
                <Play size={12} />
                <span>{pauseState.active_count > 0 ? 'Resume all' : 'Resume'}</span>
              </button>
            </div>
          </div>
        )}

        {banner && (
          <div className={`alert-banner ${banner.kind}`} role="alert">
            <HumanText
              text={banner.message}
              kind="notification"
              variant="inline"
              context="Top banner notification"
            />
            <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
              {banner.actionLabel && banner.onAction && (
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  onClick={() => {
                    const fn = banner.onAction
                    setBanner(null)
                    fn?.()
                  }}
                >
                  {banner.actionLabel}
                </button>
              )}
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => setBanner(null)}
                aria-label="Dismiss notification"
              >
                <X size={14} />
              </button>
            </div>
          </div>
        )}

        {!board || !overview || !runtime ? (
          <div className="panel">
            <div className="panel-body" style={{ color: 'var(--text-muted)' }}>
              Connecting to VibeFab...
            </div>
          </div>
        ) : (
          <>
            {view === 'dashboard' && (
              <DashboardView
                overview={overview}
                board={board}
                runtime={runtime}
                activeRepo={overview.target_repo}
                refreshToken={dashboardRefreshTick + reconnectEpoch}
                onSelectIssue={selectIssue}
                onInspectRun={handleInspectRun}
                onNavigateBoard={handleOpenBoard}
                onNavigateMonitor={handleOpenMonitor}
                onNavigateAudit={handleOpenAudit}
                onNavigateHistory={handleOpenHistory}
                onRunNext={handleRunNext}
                busyAction={busyAction || factoryPaused}
              />
            )}

            {view === 'refine' && (
              <RefinementStudioView
                activeRepo={overview.target_repo}
                demoMode={overview.demo_mode}
                initialIssueNumber={refineIssueNumber}
                onClearInitialIssue={handleClearRefineIssue}
                initialSessionId={refineSessionId}
                onSelectSession={handleSelectRefineSession}
                onNavigateBoard={handleNavigateBoardFromRefine}
                onRunIssue={handleRunIssueFromRefine}
                liveSessionsById={liveRefineSessionsById}
                liveActivitiesById={liveRefineActivitiesById}
                liveStageStartedAtById={liveRefineStartedAtById}
                onSessionDeleted={handleRefineSessionDeleted}
                reconnectEpoch={reconnectEpoch}
              />
            )}

            {view === 'audit' && (
              <SystemAuditView
                activeRepo={overview.target_repo}
                demoMode={overview.demo_mode}
                factoryHealth={overview.factory_health}
                liveAuditsById={liveAuditsById}
                liveActivitiesById={liveAuditActivitiesById}
                selectedAuditId={selectedAuditId}
                onSelectAudit={handleSelectAudit}
                onOpenRefinementSession={handleOpenRefinementSession}
                onSelectIssue={selectIssue}
                onInspectRun={handleInspectRun}
                onResolveBlock={handleResolveBlock}
                blockResolverEnabled={overview.block_resolver?.enabled ?? true}
                onFactoryHealthUpdated={(health) =>
                  setOverview((prev) => (prev ? { ...prev, factory_health: health } : prev))
                }
                reconnectEpoch={reconnectEpoch}
              />
            )}

            {view === 'board' && (
              <BoardView
                board={board}
                demoMode={overview.demo_mode}
                workerBusy={atCapacity || factoryPaused}
                activeRunsByIssue={activeRunsByIssue}
                onOpenRunInMonitor={handleOpenRunInMonitor}
                onSelectIssue={selectIssue}
                onRunIssue={handleRunIssue}
                onResolveBlock={handleResolveBlock}
                blockResolverEnabled={overview.block_resolver?.enabled ?? true}
                onDemoMergePr={handleDemoMergePr}
              />
            )}

            {view === 'dag' && (
              <DependencyGraphView
                board={board}
                demoMode={overview.demo_mode}
                workerBusy={atCapacity || factoryPaused}
                activeRunsByIssue={activeRunsByIssue}
                onOpenRunInMonitor={handleOpenRunInMonitor}
                onSelectIssue={selectIssue}
                onRunIssue={handleRunIssue}
                onDemoMergePr={handleDemoMergePr}
              />
            )}

            {view === 'monitor' && (
              <LiveMonitorView
                overview={overview}
                board={board}
                runtime={runtime}
                runs={runs}
                systemStats={systemStats}
                connected={connected}
                refreshingSystemStats={refreshingSystemStats}
                onRefreshSystemStats={handleRefreshSystemStats}
                onInspectRun={handleInspectRun}
                onSelectIssue={selectIssue}
                selectedRunId={monitorSelectedRunId}
                completedRuns={completedMonitorRuns}
                onSelectTab={handleSelectMonitorTab}
                onDismissCompletedRun={handleDismissCompletedRun}
                onCancelRun={handleCancelRun}
                onPauseRun={handlePauseRun}
                onResumeRun={handleResumeRun}
                onTogglePause={handleTogglePause}
              />
            )}

            {view === 'history' && (
              <RunHistoryView
                runs={runs}
                provenanceSummary={provenanceSummary}
                throughputSummary={throughputSummary}
                initialRunId={inspectRunId}
                initialEventId={inspectEventId}
                runScope={runScope}
                activeRepo={overview.target_repo}
                onRunScopeChange={setRunScope}
                onSelectIssue={selectIssue}
                onSelectRun={handleSelectRun}
              />
            )}
          </>
        )}
      </main>

      {selectedIssue !== null && overview && runtime && (
        <IssueDrawer
          issueNumber={selectedIssue}
          demoMode={overview.demo_mode}
          workerBusy={atCapacity || factoryPaused}
          activeRunId={activeRunsByIssue[selectedIssue] ?? null}
          onOpenRunInMonitor={handleOpenRunInMonitor}
          externalUatDefaults={overview.external_uat}
          blockResolverDefaults={overview.block_resolver}
          onClose={() => selectIssue(null)}
          onSelectIssue={(num) => selectIssue(num)}
          onRunIssue={handleRunIssue}
          onMarkReady={handleMarkIssueReady}
          onRunUat={handleRunUat}
          onResolveBlock={handleResolveBlock}
          onDemoMergePr={handleDemoMergePr}
          onInspectRun={handleInspectRun}
          onRefineIssue={(issueNum) => {
            setRefineIssueNumber(issueNum)
            navigateToView('refine')
          }}
          reconnectEpoch={reconnectEpoch}
        />
      )}

      {repoModalOpen && overview && (
        <RepoManagerModal
          reposData={reposData}
          demoMode={overview.demo_mode}
          workerBusy={runtime?.worker_state === 'running'}
          onClose={closeModal}
          onReposChanged={handleReposChanged}
        />
      )}

      {githubModalOpen && overview && (
        <GitHubAppModal
          authStatus={overview.github_auth ?? null}
          demoMode={overview.demo_mode}
          onClose={closeModal}
          onAuthChanged={(updated) => {
            setOverview((prev) => (prev ? { ...prev, github_auth: updated } : prev))
            void loadBoardAndRuns(true)
            void loadSkillsStatus(true)
          }}
        />
      )}

      {skillsModalOpen && overview && (
        <SkillsOnboardingModal
          skillsStatus={skillsStatus}
          onClose={closeModal}
          onStatusUpdated={(updated) => setSkillsStatus(updated)}
        />
      )}

      {notificationsModalOpen && overview && (
        <NotificationsModal
          notifications={notifications}
          unreadCount={unreadNotifications}
          settings={overview.notifications ?? null}
          activeRepo={overview.target_repo}
          browserNotificationsEnabled={browserNotifEnabled}
          onToggleBrowserNotifications={handleToggleBrowserNotifications}
          onClose={closeModal}
          onInspectIssue={(issueNum, repo, notifId) =>
            void handleOpenIssueFromNotification(issueNum, repo, notifId)
          }
          onAckNotification={handleAckNotification}
          onAckAll={handleAckAll}
          onSettingsUpdated={(updated) =>
            setOverview((prev) => (prev ? { ...prev, notifications: updated } : prev))
          }
          onRefreshNotifications={loadNotifications}
        />
      )}
    </div>
    </SummaryProvider>
  )
}

export default App
