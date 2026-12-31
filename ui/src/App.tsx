import {
  Activity,
  GitFork,
  History,
  KanbanSquare,
  ShieldCheck,
  Sparkles,
  X,
} from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import {
  isAndroidApp,
  notifyAndroidBridgeReady,
  notifyAndroidHumanNeeded,
  notifyAndroidTheme,
  setAndroidSwipeRefreshEnabled,
} from './androidBridge'
import { api, type EventSubscription, subscribeEvents } from './api'
import { ActiveRunStrip } from './components/ActiveRunStrip'
import { BoardView } from './components/BoardView'
import { DependencyGraphView } from './components/DependencyGraphView'
import { GitHubAppModal } from './components/GitHubAppModal'
import { RefinementStudioView } from './components/RefinementStudioView'
import { IssueDrawer } from './components/IssueDrawer'
import { LiveMonitorView } from './components/LiveMonitorView'
import { NotificationsModal } from './components/NotificationsModal'
import { RepoManagerModal } from './components/RepoManagerModal'
import { RunHistoryView } from './components/RunHistoryView'
import { CompactServerStatsStrip } from './components/ServerStatsPanel'
import { SkillsOnboardingModal } from './components/SkillsOnboardingModal'
import { SystemAuditView } from './components/SystemAuditView'
import { TopBar } from './components/TopBar'
import { formatStatusLabel } from './format'
import {
  createHistoryNavigator,
  parseRouteFromLocation,
  routesEqual,
  type ActiveModal,
  type ActiveView,
  type AppRoute,
  type NavigateOptions,
} from './navigation'
import type {
  BoardPayload,
  DaemonState,
  GitHubAuthStatus,
  RefinementActivity,
  RefinementSession,
  IssueThroughput,
  LogEntry,
  NotificationItem,
  NotificationSettings,
  OverviewPayload,
  ProvenanceSummary,
  ReposPayload,
  RunSummary,
  RuntimeState,
  SkillsStatusPayload,
  StreamEvent,
  SystemAuditActivity,
  SystemAuditReport,
  SystemStatsSnapshot,
} from './types'

interface BannerState {
  kind: 'error' | 'info' | 'urgent'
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
    Record<string, RefinementSession>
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
  const overviewRef = useRef<OverviewPayload | null>(null)
  const boardRef = useRef<BoardPayload | null>(null)
  const [banner, setBanner] = useState<BannerState | null>(initialCallback.banner)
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
      const scope = scopeOverride ?? runScope
      if (!opts?.silent) {
        setRefreshing(true)
      }
      try {
        const [boardRes, runsRes] = await Promise.all([
          api.getBoard(forceRefresh),
          api.listRuns(60, scope),
        ])
        setBoard(boardRes)
        setRuns(runsRes.runs)
        setProvenanceSummary(runsRes.provenance_summary ?? null)
        setThroughputSummary(runsRes.throughput_summary ?? null)
        return true
      } catch (err) {
        if (!opts?.silent) {
          setBanner({
            kind: 'error',
            message: err instanceof Error ? err.message : 'Failed to refresh board',
          })
        }
        return false
      } finally {
        if (!opts?.silent) {
          setRefreshing(false)
        }
      }
    },
    [runScope],
  )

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
    handleOpenIssueFromNotification,
    loadBoardAndRuns,
    loadNotifications,
    navigateRoute,
    openModal,
    reloadOverviewAndRepos,
    resyncWorkspaceState,
  })
  useEffect(() => {
    sseHandlersRef.current = {
      handleOpenIssueFromNotification,
      loadBoardAndRuns,
      loadNotifications,
      navigateRoute,
      openModal,
      reloadOverviewAndRepos,
      resyncWorkspaceState,
    }
  }, [
    handleOpenIssueFromNotification,
    loadBoardAndRuns,
    loadNotifications,
    navigateRoute,
    openModal,
    reloadOverviewAndRepos,
    resyncWorkspaceState,
  ])

  // Real-time SSE subscription (sleep/wake resilient with automatic state resync)
  useEffect(() => {
    const subscription = subscribeEvents(
      (ev: StreamEvent) => {
        const type = ev.type

        if (type === 'snapshot' && ev.runtime) {
          const rt = ev.runtime as RuntimeState
          setRuntime(rt)
          if (typeof rt.unread_notifications === 'number') {
            setUnreadNotifications(rt.unread_notifications)
          }
          if (ev.system_stats && typeof ev.system_stats === 'object') {
            setSystemStats(ev.system_stats as SystemStatsSnapshot)
          }
          return
        }

        if (type === 'system_stats' && ev.stats && typeof ev.stats === 'object') {
          setSystemStats(ev.stats as SystemStatsSnapshot)
          return
        }

        if (type === 'refinement_session_updated' && ev.session) {
          const sess = ev.session as RefinementSession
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

        if (type === 'refinement_event') {
          const sid = typeof ev.session_id === 'string' ? ev.session_id : ''
          if (sid) {
            const activity: RefinementActivity = {
              stage: typeof ev.stage === 'string' ? ev.stage : '',
              kind: typeof ev.kind === 'string' ? ev.kind : 'tool',
              label: typeof ev.label === 'string' ? ev.label : 'activity',
              status: typeof ev.status === 'string' ? ev.status : 'running',
              timestamp: typeof ev.timestamp === 'string' ? ev.timestamp : new Date().toISOString(),
            }
            setLiveRefineActivitiesById((prev) => {
              const existing = prev[sid] ?? []
              return { ...prev, [sid]: [...existing.slice(-24), activity] }
            })
            setLiveRefineStartedAtById((prev) => (sid in prev ? prev : { ...prev, [sid]: Date.now() }))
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

        if (type === 'system_audit_event') {
          const aid = typeof ev.audit_id === 'string' ? ev.audit_id : ''
          if (aid) {
            const activity: SystemAuditActivity = {
              kind: typeof ev.kind === 'string' ? ev.kind : 'tool',
              label: typeof ev.label === 'string' ? ev.label : 'Inspecting repository...',
              detail: typeof ev.detail === 'string' ? ev.detail : undefined,
              status: typeof ev.status === 'string' ? ev.status : 'running',
              timestamp: typeof ev.timestamp === 'string' ? ev.timestamp : new Date().toISOString(),
            }
            setLiveAuditActivitiesById((prev) => {
              const existing = prev[aid] ?? []
              return { ...prev, [aid]: [...existing.slice(-149), activity] }
            })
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
            void sseHandlersRef.current.reloadOverviewAndRepos()
          }
          prevRefineStageByIdRef.current = {}
          setLiveRefineSessionsById({})
          setLiveRefineActivitiesById({})
          setLiveRefineStartedAtById({})
          setLiveAuditsById({})
          setLiveAuditActivitiesById({})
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
          void sseHandlersRef.current.loadBoardAndRuns(true)
          return
        }

        if (type === 'board_updated') {
          void sseHandlersRef.current.loadBoardAndRuns(false)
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
          setRuntime((prev) =>
            prev
              ? {
                  ...prev,
                  active_run: null,
                  last_run: summary || prev.last_run,
                }
              : prev,
          )
          if (summary && summary.final_status !== 'status:needs-human') {
            setBanner({
              kind: 'info',
              message: `Finished #${summary.issue_number}: ${formatStatusLabel(summary.final_status)}${
                summary.pr_number ? ` (PR #${summary.pr_number})` : ''
              }`,
            })
          }
          void sseHandlersRef.current.loadBoardAndRuns(false)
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
      sseSubRef.current = null
      subscription.unsubscribe()
    }
  }, [navigator])

  const handleRunNext = async () => {
    setBusyAction(true)
    setBanner(null)
    try {
      await api.runNext(selectedProfile)
      navigateToView('monitor')
    } catch (err) {
      setBanner({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to start next issue',
      })
    } finally {
      setBusyAction(false)
    }
  }

  const handleRunIssue = useCallback(
    async (issueNumber: number, forceRework: boolean) => {
      setBusyAction(true)
      setBanner(null)
      try {
        await api.runIssue(issueNumber, forceRework, selectedProfile)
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
    [navigateToView, selectedProfile],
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

  const handleRunUat = async (issueNumber: number) => {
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

  const handleInspectRun = useCallback(
    (runId: string, eventId?: number | null) => {
      navigateToView('history', { runId, eventId: eventId ?? null })
    },
    [navigateToView],
  )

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
      void loadBoardAndRuns(true)
      void loadSkillsStatus(true)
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
  }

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

  return (
    <div className="app-shell">
      <TopBar
        overview={overview}
        runtime={runtime}
        skillsStatus={skillsStatus}
        connected={connected}
        selectedProfile={selectedProfile}
        onProfileChange={handleProfileChange}
        onOpenRepoModal={() => {
          void api.listRepos().then(setReposData).catch(() => {})
          openModal('repos')
        }}
        onOpenGitHubModal={() => {
          void api
            .getGitHubAuth(false)
            .then((auth) =>
              setOverview((prev) => (prev ? { ...prev, github_auth: auth } : prev)),
            )
            .catch(() => {})
          openModal('github')
        }}
        onOpenSkillsModal={() => {
          void loadSkillsStatus(false)
          openModal('skills')
        }}
        onOpenAudit={() => navigateToView('audit')}
        onOpenMonitor={() => navigateToView('monitor')}
        onReconnect={() => {
          sseSubRef.current?.reconnectNow('manual')
        }}
        onOpenNotifications={() => {
          void loadNotifications()
          void api
            .getNotificationSettings()
            .then((ns) => setOverview((prev) => (prev ? { ...prev, notifications: ns } : prev)))
            .catch(() => {})
          openModal('notifications')
        }}
        unreadNotifications={unreadNotifications}
        onRunNext={handleRunNext}
        onToggleDaemon={handleToggleDaemon}
        onRefresh={() => {
          if (!connected) {
            sseSubRef.current?.reconnectNow('manual-refresh')
          }
          if (!overview) {
            void reloadOverviewAndRepos()
          }
          void loadBoardAndRuns(true)
          void loadNotifications()
        }}
        refreshing={refreshing}
        busyAction={busyAction}
        theme={theme}
        onToggleTheme={() => setTheme((t) => (t === 'light' ? 'dark' : 'light'))}
      />

      {/* Primary View Navigation */}
      <nav className="subnav" aria-label="Dashboard views">
        <div className="nav-tabs">
          <button
            id="nav-tab-refine"
            type="button"
            className={`nav-tab ${view === 'refine' ? 'active' : ''}`}
            onClick={() => navigateToView('refine')}
          >
            <Sparkles size={15} />
            <span>Refine</span>
            {(() => {
              const runningCount = Object.values(liveRefineSessionsById).filter(
                (s) =>
                  Boolean(s.active_stage_running) &&
                  (!overview?.target_repo || s.repo_full_name === overview.target_repo),
              ).length
              if (runningCount <= 0) return null
              return (
                <>
                  <span className="conn-dot running" />
                  {runningCount > 1 && <span className="tab-count">{runningCount}</span>}
                </>
              )
            })()}
          </button>

          <button
            id="nav-tab-audit"
            type="button"
            className={`nav-tab ${view === 'audit' ? 'active' : ''}`}
            onClick={() => navigateToView('audit')}
          >
            <ShieldCheck size={15} />
            <span>Audit</span>
            {Object.values(liveAuditsById).some(
              (a) =>
                a.status === 'running' &&
                (!overview?.target_repo || a.target_repo === overview.target_repo),
            ) && <span className="conn-dot running" />}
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
            {runtime?.active_run && <span className="conn-dot running" />}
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
          <CompactServerStatsStrip
            stats={systemStats}
            onOpenMonitor={() => {
              navigateToView('monitor')
              window.requestAnimationFrame(() => {
                document
                  .getElementById('server-telemetry-panel')
                  ?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
              })
            }}
          />
          {overview && (
            <span className="mono subnav-limits-text">
              Limits:{' '}
              {overview.guardrails.max_rework_cycles > 0
                ? `${overview.guardrails.max_rework_cycles} rework`
                : `stagnation ≤ ${overview.guardrails.max_stagnant_cycles ?? 3}`}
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
          onOpenMonitor={() => navigateToView('monitor')}
        />
      )}

      <main className="main-content">
        {banner && (
          <div className={`alert-banner ${banner.kind}`} role="alert">
            <span>{banner.message}</span>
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
            {view === 'refine' && (
              <RefinementStudioView
                activeRepo={overview.target_repo}
                demoMode={overview.demo_mode}
                initialIssueNumber={refineIssueNumber}
                onClearInitialIssue={handleClearRefineIssue}
                initialSessionId={refineSessionId}
                onSelectSession={(sessionId, opts) =>
                  navigateRoute({ view: 'refine', sessionId }, opts)
                }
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
                liveAuditsById={liveAuditsById}
                liveActivitiesById={liveAuditActivitiesById}
                selectedAuditId={selectedAuditId}
                onSelectAudit={(auditId) => navigateRoute({ view: 'audit', auditId })}
                onOpenRefinementSession={(sessionId) => {
                  navigateToView('refine', { sessionId })
                }}
                reconnectEpoch={reconnectEpoch}
              />
            )}

            {view === 'board' && (
              <BoardView
                board={board}
                demoMode={overview.demo_mode}
                workerBusy={runtime.worker_state === 'running'}
                onSelectIssue={selectIssue}
                onRunIssue={handleRunIssue}
                onDemoMergePr={handleDemoMergePr}
              />
            )}

            {view === 'dag' && (
              <DependencyGraphView
                board={board}
                demoMode={overview.demo_mode}
                workerBusy={runtime.worker_state === 'running'}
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
                onRefreshSystemStats={() => void refreshSystemStats(true)}
                selectedProfile={selectedProfile}
                onRunNext={handleRunNext}
                onRunIssue={handleRunIssue}
                onStartDaemon={handleStartDaemon}
                onStopDaemon={handleStopDaemon}
                onInspectRun={handleInspectRun}
                onSelectIssue={selectIssue}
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
                onSelectRun={(runId, eventId) =>
                  navigateRoute({ view: 'history', runId, eventId: eventId ?? null })
                }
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
          onClose={() => selectIssue(null)}
          onSelectIssue={(num) => selectIssue(num)}
          onRunIssue={handleRunIssue}
          onMarkReady={handleMarkIssueReady}
          onRunUat={handleRunUat}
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
  )
}

export default App
