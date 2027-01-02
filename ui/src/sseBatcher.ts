import type {
  ActiveRunState,
  LogEntry,
  RefinementActivity,
  SchedulerStatus,
  StreamEvent,
  SystemAuditActivity,
  SystemStatsSnapshot,
} from './types'

export interface SseBatchFlush {
  logs: LogEntry[]
  /** Coalesced active run snapshots keyed by `run_id` so concurrent runs never overwrite one another. */
  activeRunsById: Record<string, ActiveRunState>
  /** Backward-compatible pointer to the most recently updated active run in this flush. */
  latestActiveRun: ActiveRunState | null
  hasActiveRunUpdate: boolean
  latestSystemStats: SystemStatsSnapshot | null
  latestSchedulerStatus: SchedulerStatus | null
  refinementEventsById: Record<string, RefinementActivity[]>
  auditEventsById: Record<string, SystemAuditActivity[]>
}

export interface SseBatcherOptions {
  /** Minimum cadence (ms) between batched state flushes. Defaults to 150ms. */
  flushIntervalMs?: number
  /** Invoked once per flush window with all coalesced high-frequency events. */
  onFlushBatch: (batch: SseBatchFlush) => void
  /** Invoked immediately for critical state transitions. */
  onImmediateEvent: (event: StreamEvent) => void
  setTimeoutFn?: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>
  clearTimeoutFn?: (id: ReturnType<typeof setTimeout>) => void
}

export interface SseEventBatcher {
  push: (event: StreamEvent) => void
  flush: () => void
  clear: () => void
  dispose: () => void
  hasPending: () => boolean
}

const MAX_BUFFERED_LOGS = 200
const MAX_BUFFERED_REFINEMENT_ACTIVITIES = 25
const MAX_BUFFERED_AUDIT_ACTIVITIES = 150

/** Events that completely replace or reset workspace state; discard older buffered deltas. */
const RESET_EVENTS = new Set(['snapshot', 'repo_switched'])

/** Critical events that should flush any queued deltas first to preserve causal ordering. */
const ORDERED_IMMEDIATE_EVENTS = new Set([
  'worker_state',
  'daemon_state',
  'factory_pause_state',
  'run_finished',
  'run_error',
  'refinement_session_updated',
  'system_audit_started',
  'system_audit_completed',
  'system_audit_failed',
  'system_audit_updated',
])

/** Critical events that fire immediately without needing to disturb unrelated buffered deltas. */
const INDEPENDENT_IMMEDIATE_EVENTS = new Set([
  'profile_switched',
  'github_auth_updated',
  'repos_updated',
  'board_updated',
  'notification',
  'notifications_updated',
  'notification_settings_updated',
])

export function createSseEventBatcher(options: SseBatcherOptions): SseEventBatcher {
  const flushIntervalMs = options.flushIntervalMs ?? 150
  const setTimeoutFn = options.setTimeoutFn ?? ((fn, ms) => setTimeout(fn, ms))
  const clearTimeoutFn = options.clearTimeoutFn ?? ((id) => clearTimeout(id))

  let timer: ReturnType<typeof setTimeout> | null = null
  let disposed = false

  let pendingLogs: LogEntry[] = []
  let pendingActiveRunsById: Record<string, ActiveRunState> = {}
  let pendingLatestActiveRun: ActiveRunState | null = null
  let hasPendingActiveRun = false
  let pendingSystemStats: SystemStatsSnapshot | null = null
  let pendingSchedulerStatus: SchedulerStatus | null = null
  let pendingRefinementEvents: Record<string, RefinementActivity[]> = {}
  let pendingAuditEvents: Record<string, SystemAuditActivity[]> = {}

  function hasPending(): boolean {
    return (
      pendingLogs.length > 0 ||
      hasPendingActiveRun ||
      pendingSystemStats !== null ||
      pendingSchedulerStatus !== null ||
      Object.keys(pendingRefinementEvents).length > 0 ||
      Object.keys(pendingAuditEvents).length > 0
    )
  }

  function clearTimer(): void {
    if (timer !== null) {
      clearTimeoutFn(timer)
      timer = null
    }
  }

  function clear(): void {
    clearTimer()
    pendingLogs = []
    pendingActiveRunsById = {}
    pendingLatestActiveRun = null
    hasPendingActiveRun = false
    pendingSystemStats = null
    pendingSchedulerStatus = null
    pendingRefinementEvents = {}
    pendingAuditEvents = {}
  }

  function flush(): void {
    clearTimer()
    if (disposed || !hasPending()) return
    const batch: SseBatchFlush = {
      logs: pendingLogs,
      activeRunsById: pendingActiveRunsById,
      latestActiveRun: pendingLatestActiveRun,
      hasActiveRunUpdate: hasPendingActiveRun,
      latestSystemStats: pendingSystemStats,
      latestSchedulerStatus: pendingSchedulerStatus,
      refinementEventsById: pendingRefinementEvents,
      auditEventsById: pendingAuditEvents,
    }
    pendingLogs = []
    pendingActiveRunsById = {}
    pendingLatestActiveRun = null
    hasPendingActiveRun = false
    pendingSystemStats = null
    pendingSchedulerStatus = null
    pendingRefinementEvents = {}
    pendingAuditEvents = {}
    options.onFlushBatch(batch)
  }

  function scheduleFlush(): void {
    if (disposed || timer !== null) return
    timer = setTimeoutFn(() => {
      timer = null
      flush()
    }, flushIntervalMs)
  }

  function push(ev: StreamEvent): void {
    if (disposed) return
    const type = ev.type

    if (RESET_EVENTS.has(type)) {
      clear()
      options.onImmediateEvent(ev)
      return
    }

    if (ORDERED_IMMEDIATE_EVENTS.has(type)) {
      if (hasPending()) {
        flush()
      }
      options.onImmediateEvent(ev)
      return
    }

    if (INDEPENDENT_IMMEDIATE_EVENTS.has(type)) {
      options.onImmediateEvent(ev)
      return
    }

    if (type === 'log') {
      const entry = ev as unknown as LogEntry
      pendingLogs.push(entry)
      if (pendingLogs.length > MAX_BUFFERED_LOGS) {
        pendingLogs = pendingLogs.slice(-MAX_BUFFERED_LOGS)
      }
      scheduleFlush()
      return
    }

    if (type === 'system_stats' && ev.stats && typeof ev.stats === 'object') {
      pendingSystemStats = ev.stats as SystemStatsSnapshot
      scheduleFlush()
      return
    }

    if (
      type === 'scheduler_status' &&
      ev.scheduler_status &&
      typeof ev.scheduler_status === 'object'
    ) {
      pendingSchedulerStatus = ev.scheduler_status as SchedulerStatus
      scheduleFlush()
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
        const list = pendingRefinementEvents[sid] ?? []
        list.push(activity)
        pendingRefinementEvents[sid] =
          list.length > MAX_BUFFERED_REFINEMENT_ACTIVITIES
            ? list.slice(-MAX_BUFFERED_REFINEMENT_ACTIVITIES)
            : list
        scheduleFlush()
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
        const list = pendingAuditEvents[aid] ?? []
        list.push(activity)
        pendingAuditEvents[aid] =
          list.length > MAX_BUFFERED_AUDIT_ACTIVITIES
            ? list.slice(-MAX_BUFFERED_AUDIT_ACTIVITIES)
            : list
        scheduleFlush()
      }
      return
    }

    if (ev.active_run && typeof ev.active_run === 'object') {
      const runObj = ev.active_run as ActiveRunState
      const key =
        (typeof runObj.run_id === 'string' && runObj.run_id.trim()) ||
        (typeof ev.run_id === 'string' && ev.run_id.trim()) ||
        (typeof runObj.issue_number === 'number' ? `issue-${runObj.issue_number}` : '__default__')
      pendingActiveRunsById[key] = runObj
      pendingLatestActiveRun = runObj
      hasPendingActiveRun = true
      scheduleFlush()
      return
    }

    // Any other unrecognized event passes through immediately
    options.onImmediateEvent(ev)
  }

  function dispose(): void {
    disposed = true
    clear()
  }

  return { push, flush, clear, dispose, hasPending }
}
