import type {
  BoardPayload,
  DaemonState,
  DashboardPayload,
  FactoryPauseState,
  GitHubAuthStatus,
  GitHubRepoEntry,
  HumanSummaryLookupResponse,
  HumanSummaryResult,
  RefinementContextPayload,
  RefinementLesson,
  RefinementSession,
  RefinementSessionSummary,
  IssueDetail,
  IssueLifecyclePayload,
  ManifestStartResponse,
  NotificationItem,
  NotificationSettings,
  NotificationsPayload,
  OnboardingInterviewExchange,
  OnboardingInterviewTurn,
  OverviewPayload,
  PublishResult,
  ReposPayload,
  RoleEventArtifact,
  RunDetailPayload,
  RunsListPayload,
  SkillsOnboardPayload,
  SkillsStatusPayload,
  StreamEvent,
  SummaryKind,
  SystemAuditDetailPayload,
  SystemAuditRunResponse,
  SystemAuditSendToRefinementResponse,
  SystemAuditsListPayload,
  SystemStatsSnapshot,
  TestNotificationResponse,
  UIVerificationReport,
} from './types'
import { createSseSubscription, type EventSubscription } from './sseClient'

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = {}
  if (init?.body) {
    headers['Content-Type'] = 'application/json'
  }
  const res = await fetch(url, {
    ...init,
    headers: { ...headers, ...(init?.headers as Record<string, string> | undefined) },
  })
  if (!res.ok) {
    let detail = `HTTP ${res.status}`
    try {
      const errData = await res.json()
      if (errData && typeof errData.detail === 'string') {
        detail = errData.detail
      }
    } catch {
      // keep status message
    }
    throw new Error(detail)
  }
  return (await res.json()) as T
}

export const api = {
  getOverview: () => requestJson<OverviewPayload>('/api/overview'),
  getDashboard: (opts?: {
    scope?: 'repo' | 'all'
    days?: number
    benchmark?: string
    frontierEfficiency?: number
  }) => {
    const params = new URLSearchParams()
    if (opts?.scope) params.set('scope', opts.scope)
    if (opts?.days !== undefined) params.set('days', String(opts.days))
    if (opts?.benchmark) params.set('benchmark', opts.benchmark)
    if (opts?.frontierEfficiency !== undefined) {
      params.set('frontier_efficiency', String(opts.frontierEfficiency))
    }
    const qs = params.toString()
    return requestJson<DashboardPayload>(`/api/dashboard${qs ? `?${qs}` : ''}`)
  },
  getSystemStats: (refresh = false) =>
    requestJson<SystemStatsSnapshot>(`/api/system/stats${refresh ? '?refresh=true' : ''}`),
  selectProfile: (profile: string) =>
    requestJson<OverviewPayload>('/api/profile/select', {
      method: 'POST',
      body: JSON.stringify({ profile }),
    }),
  getGitHubAuth: (verify = false) =>
    requestJson<GitHubAuthStatus>(`/api/github/auth${verify ? '?verify=true' : ''}`),
  verifyGitHubApp: () =>
    requestJson<GitHubAuthStatus>('/api/github/app/verify', { method: 'POST' }),
  startGitHubAppManifest: (params: {
    app_name?: string
    org?: string | null
    webhook_url?: string | null
    webhook_auto_run?: boolean
  }) =>
    requestJson<ManifestStartResponse>('/api/github/app/manifest-start', {
      method: 'POST',
      body: JSON.stringify(params),
    }),
  configureGitHubApp: (params: {
    app_id: string
    private_key_path?: string | null
    private_key_pem?: string | null
    installation_id?: number | null
    app_slug?: string | null
    webhook_secret?: string | null
    webhook_auto_run?: boolean | null
  }) =>
    requestJson<GitHubAuthStatus>('/api/github/app/configure', {
      method: 'POST',
      body: JSON.stringify(params),
    }),
  disconnectGitHubApp: () =>
    requestJson<GitHubAuthStatus>('/api/github/app', { method: 'DELETE' }),
  listRepos: () => requestJson<ReposPayload>('/api/repos'),
  listGitHubRepos: () =>
    requestJson<{ repos: GitHubRepoEntry[]; auth_mode?: string; install_url?: string | null }>(
      '/api/repos/github',
    ),
  selectRepo: (fullName: string, defaultBranch?: string) =>
    requestJson<ReposPayload>('/api/repos/select', {
      method: 'POST',
      body: JSON.stringify({
        full_name: fullName,
        default_branch: defaultBranch || null,
      }),
    }),
  updateReposDir: (reposDir: string | null) =>
    requestJson<ReposPayload>('/api/repos/settings', {
      method: 'POST',
      body: JSON.stringify({ repos_dir: reposDir }),
    }),
  addCustomRepo: (
    fullName: string,
    defaultBranch = 'main',
    activate = true,
    source = 'custom',
  ) =>
    requestJson<ReposPayload>('/api/repos/custom', {
      method: 'POST',
      body: JSON.stringify({
        full_name: fullName,
        default_branch: defaultBranch,
        activate,
        source,
      }),
    }),
  removeCustomRepo: (fullName: string) => {
    const [owner, repo] = fullName.split('/')
    return requestJson<ReposPayload>(
      `/api/repos/custom/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}`,
      { method: 'DELETE' },
    )
  },
  getBoard: (refresh = false) =>
    requestJson<BoardPayload>(`/api/board${refresh ? '?refresh=true' : ''}`),
  getIssueDetail: (issueNumber: number) =>
    requestJson<IssueDetail>(`/api/issues/${issueNumber}`),
  markIssueReady: (issueNumber: number) =>
    requestJson<IssueDetail>(`/api/issues/${issueNumber}/mark-ready`, {
      method: 'POST',
    }),
  getIssueLifecycle: (issueNumber: number) =>
    requestJson<IssueLifecyclePayload>(`/api/issues/${issueNumber}/lifecycle`),
  runNext: (profile?: string) =>
    requestJson<{ started: boolean; profile: string; run_id?: string | null }>('/api/actions/run-next', {
      method: 'POST',
      body: JSON.stringify({ profile: profile || null }),
    }),
  runIssue: (issueNumber: number, forceRework = false, profile?: string) =>
    requestJson<{ started: boolean; issue_number: number; run_id?: string | null }>(
      '/api/actions/run-issue',
      {
        method: 'POST',
        body: JSON.stringify({
          issue_number: issueNumber,
          force_rework: forceRework,
          profile: profile || null,
        }),
      },
    ),
  pauseRun: (runId: string, reason?: string) =>
    requestJson<{
      paused: boolean
      run_id: string
      issue_number?: number | null
      pause: FactoryPauseState
    }>(`/api/runs/${encodeURIComponent(runId)}/pause`, {
      method: 'POST',
      body: JSON.stringify({ reason: reason ?? '' }),
    }),
  resumeRun: (runId: string) =>
    requestJson<{
      resumed: boolean
      run_id: string
      issue_number?: number | null
      pause: FactoryPauseState
    }>(`/api/runs/${encodeURIComponent(runId)}/resume`, {
      method: 'POST',
    }),
  cancelRun: (runId: string) =>
    requestJson<{ cancelled: boolean; run_id: string; issue_number?: number | null }>(
      `/api/runs/${encodeURIComponent(runId)}/cancel`,
      { method: 'POST' },
    ),
  runUat: (
    issueNumber: number,
    opts?: {
      provider?: string | null
      model?: string | null
      effort?: string | null
      skill?: string | null
      auto_merge?: boolean | null
    },
  ) =>
    requestJson<{ started: boolean; issue_number: number; provider: string; model: string; effort: string }>(
      '/api/actions/run-uat',
      {
        method: 'POST',
        body: JSON.stringify({
          issue_number: issueNumber,
          provider: opts?.provider ?? null,
          model: opts?.model ?? null,
          effort: opts?.effort ?? null,
          skill: opts?.skill ?? null,
          auto_merge: opts?.auto_merge ?? null,
        }),
      },
    ),
  resolveBlock: (
    issueNumber: number,
    opts?: {
      provider?: string | null
      model?: string | null
      effort?: string | null
      force?: boolean
    },
  ) =>
    requestJson<{
      started: boolean
      mode: string
      issue_number: number
      provider: string
      model: string
      effort: string
    }>('/api/actions/resolve-block', {
      method: 'POST',
      body: JSON.stringify({
        issue_number: issueNumber,
        provider: opts?.provider ?? null,
        model: opts?.model ?? null,
        effort: opts?.effort ?? null,
        force: opts?.force ?? true,
      }),
    }),
  startDaemon: (intervalSeconds?: number, profile?: string) =>
    requestJson<DaemonState>('/api/actions/daemon/start', {
      method: 'POST',
      body: JSON.stringify({
        interval_seconds: intervalSeconds || null,
        profile: profile || null,
      }),
    }),
  stopDaemon: () =>
    requestJson<DaemonState>('/api/actions/daemon/stop', {
      method: 'POST',
    }),
  getPauseState: () => requestJson<FactoryPauseState>('/api/actions/pause'),
  pauseFactory: (reason?: string) =>
    requestJson<FactoryPauseState>('/api/actions/pause', {
      method: 'POST',
      body: JSON.stringify({ reason: reason ?? '' }),
    }),
  resumeFactory: () =>
    requestJson<FactoryPauseState>('/api/actions/resume', {
      method: 'POST',
    }),
  refreshBoard: () =>
    requestJson<BoardPayload>('/api/actions/refresh', {
      method: 'POST',
    }),
  demoMergePr: (issueNumber: number) =>
    requestJson<{ merged: boolean; issue_number: number; affected_dependents: number[] }>(
      `/api/demo/merge-pr/${issueNumber}`,
      { method: 'POST' },
    ),
  listRuns: (limit = 50, scope: 'repo' | 'all' = 'repo') =>
    requestJson<RunsListPayload>(`/api/runs?limit=${limit}&scope=${scope}`),
  getRunDetail: (runId: string) =>
    requestJson<RunDetailPayload>(`/api/runs/${encodeURIComponent(runId)}`),
  getRunEvent: (runId: string, eventId: number) =>
    requestJson<RoleEventArtifact>(
      `/api/runs/${encodeURIComponent(runId)}/events/${eventId}`,
    ),
  getRunDiff: async (runId: string): Promise<string> => {
    const res = await fetch(`/api/runs/${encodeURIComponent(runId)}/diff`)
    if (!res.ok) {
      throw new Error(`No diff artifact available (HTTP ${res.status})`)
    }
    return await res.text()
  },
  getRunUiVerification: (runId: string) =>
    requestJson<UIVerificationReport>(
      `/api/runs/${encodeURIComponent(runId)}/ui-verification`,
    ),
  listNotifications: (opts?: {
    limit?: number
    unreadOnly?: boolean
    sinceId?: number
    scope?: 'all' | 'repo'
  }) => {
    const params = new URLSearchParams()
    if (opts?.limit) params.set('limit', String(opts.limit))
    if (opts?.unreadOnly) params.set('unread_only', 'true')
    if (opts?.sinceId) params.set('since_id', String(opts.sinceId))
    params.set('scope', opts?.scope ?? 'all')
    return requestJson<NotificationsPayload>(`/api/notifications?${params.toString()}`)
  },
  ackNotification: (notificationId: number) =>
    requestJson<{ notification: NotificationItem; unread_count: number }>(
      `/api/notifications/${notificationId}/ack`,
      { method: 'POST' },
    ),
  ackAllNotifications: (scope: 'all' | 'repo' = 'all') =>
    requestJson<{ acknowledged_count: number; unread_count: number }>(
      '/api/notifications/ack-all',
      {
        method: 'POST',
        body: JSON.stringify({ scope }),
      },
    ),
  getNotificationSettings: () =>
    requestJson<NotificationSettings>('/api/notifications/settings'),
  updateNotificationSettings: (payload: Record<string, unknown>) =>
    requestJson<NotificationSettings>('/api/notifications/settings', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  sendTestNotification: (issueNumber?: number | null) =>
    requestJson<TestNotificationResponse>('/api/notifications/test', {
      method: 'POST',
      body: JSON.stringify({ issue_number: issueNumber ?? null }),
    }),

  // Refinement Studio API
  getRefinementContext: () => requestJson<RefinementContextPayload>('/api/refinement/context'),
  listRefinementSessions: (limit = 50) =>
    requestJson<{ repo_full_name: string; sessions: RefinementSessionSummary[] }>(
      `/api/refinement/sessions?limit=${limit}`,
    ),
  getRefinementSession: (sessionId: string) =>
    requestJson<RefinementSession>(`/api/refinement/sessions/${encodeURIComponent(sessionId)}`),
  createRefinementSession: (payload: {
    title: string
    raw_input: string
    mode?: string
    refinement_depth?: 'auto' | 'fast' | 'guided' | 'full'
    source_issue_number?: number | null
    adr_policy?: string
    sanitization_enabled?: boolean
    grill_enabled?: boolean
    provider?: string | null
    model?: string | null
    effort?: string | null
    overlay_skill?: string | null
  }) =>
    requestJson<RefinementSession>('/api/refinement/sessions', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateRefinementSession: (sessionId: string, patch: Record<string, unknown>) =>
    requestJson<RefinementSession>(`/api/refinement/sessions/${encodeURIComponent(sessionId)}`, {
      method: 'PATCH',
      body: JSON.stringify(patch),
    }),
  deleteRefinementSession: (sessionId: string) =>
    requestJson<{ deleted: boolean; session_id: string }>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}`,
      { method: 'DELETE' },
    ),
  groundRefinementSession: (
    sessionId: string,
    asyncRun = false,
    groundingMode?: 'deterministic' | 'local' | 'frontier',
  ) => {
    const qs = new URLSearchParams()
    if (asyncRun) qs.set('async_run', 'true')
    if (groundingMode) qs.set('grounding_mode', groundingMode)
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return requestJson<RefinementSession>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}/ground${suffix}`,
      { method: 'POST' },
    )
  },
  fastRefineSession: (
    sessionId: string,
    opts?: {
      async_run?: boolean
      auto_publish?: boolean
      queue_label?: string
      grounding_mode?: 'deterministic' | 'local'
    },
  ) => {
    const qs = new URLSearchParams()
    if (opts?.async_run) qs.set('async_run', 'true')
    if (opts?.auto_publish) qs.set('auto_publish', 'true')
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return requestJson<RefinementSession>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}/fast-refine${suffix}`,
      {
        method: 'POST',
        body: JSON.stringify({
          auto_publish: opts?.auto_publish ?? false,
          queue_label: opts?.queue_label ?? null,
          grounding_mode: opts?.grounding_mode ?? null,
        }),
      },
    )
  },
  clarifyRefinementSession: (sessionId: string, asyncRun = false) =>
    requestJson<RefinementSession>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}/clarify${asyncRun ? '?async_run=true' : ''}`,
      { method: 'POST' },
    ),
  answerRefinementGrill: (
    sessionId: string,
    payload: {
      selected_option_id?: string | null
      custom_answer?: string
      finish_early?: boolean
    },
    asyncRun = false,
  ) =>
    requestJson<RefinementSession>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}/grill/answer${asyncRun ? '?async_run=true' : ''}`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),
  submitRefinementDecisions: (
    sessionId: string,
    payload: {
      selections: Record<string, string>
      custom_answers?: Record<string, string>
      adr_mode_selected?: string
      adr_markdown?: string
    },
  ) =>
    requestJson<RefinementSession>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}/decisions`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),
  sliceRefinementSession: (sessionId: string, asyncRun = false) =>
    requestJson<RefinementSession>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}/slice${asyncRun ? '?async_run=true' : ''}`,
      { method: 'POST' },
    ),
  refineSessionStory: (
    sessionId: string,
    storyKey: string,
    action: string,
    instruction = '',
    asyncRun = false,
  ) =>
    requestJson<RefinementSession>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}/stories/${encodeURIComponent(storyKey)}/refine${asyncRun ? '?async_run=true' : ''}`,
      {
        method: 'POST',
        body: JSON.stringify({ action, instruction }),
      },
    ),
  dorAuditRefinementSession: (sessionId: string, asyncRun = false) =>
    requestJson<RefinementSession>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}/dor-audit${asyncRun ? '?async_run=true' : ''}`,
      { method: 'POST' },
    ),
  autoFixRefinementSession: (sessionId: string, asyncRun = false) =>
    requestJson<RefinementSession>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}/auto-fix${asyncRun ? '?async_run=true' : ''}`,
      { method: 'POST' },
    ),
  publishRefinementSession: (
    sessionId: string,
    opts?: {
      queue_label?: string
      adr_mode?: string
      dry_run?: boolean
      allow_dor_override?: boolean
    },
  ) =>
    requestJson<{ session: RefinementSession; publish_result: PublishResult }>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}/publish`,
      {
        method: 'POST',
        body: JSON.stringify(opts ?? {}),
      },
    ),
  cancelRefinementSession: (sessionId: string) =>
    requestJson<{ canceled: boolean; session_id: string }>(
      `/api/refinement/sessions/${encodeURIComponent(sessionId)}/cancel`,
      { method: 'POST' },
    ),
  listRefinementLessons: () =>
    requestJson<{ repo_full_name: string; lessons: RefinementLesson[] }>('/api/refinement/lessons'),
  harvestRefinementLessons: () =>
    requestJson<{ repo_full_name: string; lessons: RefinementLesson[] }>(
      '/api/refinement/lessons/harvest',
      { method: 'POST' },
    ),
  promoteRefinementLesson: (lessonId: string, openPr = true) =>
    requestJson<{ lesson: RefinementLesson }>(
      `/api/refinement/lessons/${encodeURIComponent(lessonId)}/promote`,
      {
        method: 'POST',
        body: JSON.stringify({ open_pr: openPr }),
      },
    ),
  dismissRefinementLesson: (lessonId: string) =>
    requestJson<{ lesson: RefinementLesson }>(
      `/api/refinement/lessons/${encodeURIComponent(lessonId)}/dismiss`,
      { method: 'POST' },
    ),
  scaffoldRefinementOverlay: (openPr = false) =>
    requestJson<{ repo_full_name: string; path: string; content: string; pr_url: string }>(
      '/api/refinement/scaffold-overlay',
      {
        method: 'POST',
        body: JSON.stringify({ open_pr: openPr }),
      },
    ),
  getSkillsStatus: () => requestJson<SkillsStatusPayload>('/api/skills/status'),
  runSkillsInterview: (params: {
    exchanges: OnboardingInterviewExchange[]
    use_frontier?: boolean
    provider?: string | null
    model?: string | null
    effort?: string | null
    max_turns?: number
  }) =>
    requestJson<OnboardingInterviewTurn>('/api/skills/interview', {
      method: 'POST',
      body: JSON.stringify(params),
    }),
  onboardSkills: (params: {
    phases?: string[] | null
    force?: boolean
    use_frontier?: boolean
    include_agents_md?: boolean | null
    interview_exchanges?: OnboardingInterviewExchange[]
    provider?: string | null
    model?: string | null
    effort?: string | null
    dry_run?: boolean
    open_pr?: boolean
  }) =>
    requestJson<SkillsOnboardPayload>('/api/skills/onboard', {
      method: 'POST',
      body: JSON.stringify(params),
    }),
  listSystemAudits: (limit = 50, scope: 'repo' | 'all' = 'repo') =>
    requestJson<SystemAuditsListPayload>(`/api/system-audits?limit=${limit}&scope=${scope}`),
  getSystemAudit: (auditId: string) =>
    requestJson<SystemAuditDetailPayload>(
      `/api/system-audits/${encodeURIComponent(auditId)}`,
    ),
  runSystemAudit: (params?: {
    focus_components?: string[] | null
    provider?: string | null
    model?: string | null
    effort?: string | null
    async_run?: boolean
  }) =>
    requestJson<SystemAuditRunResponse>('/api/system-audits/run', {
      method: 'POST',
      body: JSON.stringify({
        focus_components: params?.focus_components ?? null,
        provider: params?.provider ?? null,
        model: params?.model ?? null,
        effort: params?.effort ?? null,
        async_run: params?.async_run ?? true,
      }),
    }),
  cancelSystemAudit: (auditId: string) =>
    requestJson<{ audit_id: string; canceled: boolean }>(
      `/api/system-audits/${encodeURIComponent(auditId)}/cancel`,
      { method: 'POST' },
    ),
  sendSystemAuditToRefinement: (
    auditId: string,
    params: {
      finding_ids: string[] | 'all_high_critical'
      mode?: string | null
      title?: string | null
    },
  ) =>
    requestJson<SystemAuditSendToRefinementResponse>(
      `/api/system-audits/${encodeURIComponent(auditId)}/send-to-refinement`,
      {
        method: 'POST',
        body: JSON.stringify({
          finding_ids: params.finding_ids,
          mode: params.mode ?? null,
          title: params.title ?? null,
        }),
      },
    ),
  autoRemediateSystemAudit: (auditId: string, asyncRun = false) =>
    requestJson<SystemAuditRunResponse>(
      `/api/system-audits/${encodeURIComponent(auditId)}/auto-remediate${asyncRun ? '?async_run=true' : ''}`,
      { method: 'POST' },
    ),
  dismissFactoryHealthAlert: (alertId?: string) =>
    requestJson<{ dismissed: string; cutoff: string; factory_health: import('./types').FactoryHealthReport }>(
      '/api/factory-health/dismiss',
      {
        method: 'POST',
        body: JSON.stringify({ alert_id: alertId ?? null }),
      },
    ),
  lookupSummaries: (items: { text: string; kind: SummaryKind; context?: string }[]) =>
    requestJson<HumanSummaryLookupResponse>('/api/summaries/lookup', {
      method: 'POST',
      body: JSON.stringify({ items }),
    }),
  summarizeText: (params: {
    text: string
    kind: SummaryKind
    context?: string
    force?: boolean
    regenerate?: boolean
  }) =>
    requestJson<HumanSummaryResult>('/api/summaries/summarize', {
      method: 'POST',
      body: JSON.stringify({
        text: params.text,
        kind: params.kind,
        context: params.context ?? null,
        force: params.force ?? false,
        regenerate: params.regenerate ?? false,
      }),
    }),
}

export type { EventSubscription } from './sseClient'

export function subscribeEvents(
  onEvent: (event: StreamEvent) => void,
  onStatusChange?: (connected: boolean) => void,
  onReconnect?: (reason: string) => void,
): EventSubscription {
  return createSseSubscription({
    url: '/api/stream',
    onEvent,
    onStatusChange,
    onReconnect,
  })
}
