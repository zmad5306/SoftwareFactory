import type {
  ActiveRunState,
  CompletedMonitorRun,
  LiveActivityItem,
  LogEntry,
  SchedulerStatus,
  TokenUsage,
} from './types'

function uncachedTokenCount(usage?: Partial<TokenUsage> | null): number {
  if (!usage) return 0
  const prompt = usage.prompt_tokens ?? 0
  const cached = usage.cached_tokens ?? 0
  const completion = usage.completion_tokens ?? 0
  return Math.max(0, prompt - cached) + completion
}

export type RunTabTone = 'running' | 'amber' | 'crimson' | 'emerald'

export interface MonitorTabEntry {
  run: ActiveRunState
  completed?: CompletedMonitorRun
}

export interface FleetMetrics {
  combinedTps: number
  combinedTokens: number
  combinedCost: number
  attentionCount: number
}

export interface MergedSummaryActivity {
  item: LiveActivityItem
  issueNumber: number
  runId: string
}

export function secondsSinceIso(iso: string | undefined, nowMs: number): number {
  if (!iso) return 0
  const ts = Date.parse(iso)
  if (Number.isNaN(ts)) return 0
  return Math.max(0, Math.floor((nowMs - ts) / 1000))
}

export function truncateMonitorTitle(title: string, maxLen = 22): string {
  const clean = (title || '').trim()
  if (clean.length <= maxLen) return clean
  return `${clean.slice(0, maxLen - 1).trimEnd()}…`
}

export function getRunTabTone(
  run: ActiveRunState,
  nowMs: number,
  completed?: CompletedMonitorRun,
): RunTabTone {
  if (completed) {
    if (completed.error) return 'crimson'
    const st = completed.summary?.final_status || ''
    if (st === 'status:done' || st === 'status:ready-for-merge' || st === 'status:ready-for-uat') {
      return 'emerald'
    }
    if (st === 'status:blocked' || st === 'status:needs-human') return 'crimson'
    return 'amber'
  }
  if (run.paused) {
    return 'amber'
  }
  const idle = secondsSinceIso(run.last_activity_at || run.started_at, nowMs)
  if (idle >= 180) return 'crimson'
  if (
    run.rework_cycles > 0 ||
    run.current_stage === 'fallback_unblock' ||
    Boolean(run.fallback_reason) ||
    idle >= 75
  ) {
    return 'amber'
  }
  return 'running'
}

export function buildMonitorTabEntries(
  activeRuns: ActiveRunState[],
  completedRuns: Record<string, CompletedMonitorRun>,
): MonitorTabEntry[] {
  const activeIdSet = new Set(activeRuns.map((r) => r.run_id))
  const retainedCompleted = Object.values(completedRuns)
    .filter((c) => Boolean(c.run_id) && !activeIdSet.has(c.run_id))
    .sort((a, b) => Date.parse(b.finished_at) - Date.parse(a.finished_at))
  return [
    ...activeRuns.map((run) => ({ run, completed: undefined })),
    ...retainedCompleted.map((completed) => ({ run: completed.run, completed })),
  ]
}

export interface ReconcileActiveRunsResult {
  nextRuns: ActiveRunState[]
  removedRuns: ActiveRunState[]
  missingRunIds: string[]
  changed: boolean
}

/**
 * Reconcile client-side active runs against the server's authoritative `active_run_ids`.
 * Removes ghost runs that already finished on the server and surfaces any server-active run IDs
 * missing on the client so the caller can trigger a resync.
 */
export function reconcileActiveRuns(
  currentRuns: ActiveRunState[],
  authoritativeRunIds: readonly string[],
): ReconcileActiveRunsResult {
  const allowed = new Set(
    authoritativeRunIds
      .filter((id): id is string => typeof id === 'string')
      .map((id) => id.trim())
      .filter((id) => id.length > 0),
  )
  const nextRuns: ActiveRunState[] = []
  const removedRuns: ActiveRunState[] = []
  const present = new Set<string>()
  for (const run of currentRuns) {
    const rid = run.run_id?.trim() ?? ''
    if (rid ? !allowed.has(rid) : allowed.size === 0) {
      removedRuns.push(run)
    } else {
      nextRuns.push(run)
      if (rid) present.add(rid)
    }
  }
  const missingRunIds: string[] = []
  for (const rid of allowed) {
    if (!present.has(rid)) {
      missingRunIds.push(rid)
    }
  }
  return {
    nextRuns,
    removedRuns,
    missingRunIds,
    changed: removedRuns.length > 0,
  }
}

export function resolveMonitorEffectiveTab(params: {
  activeRuns: ActiveRunState[]
  allTabRuns: MonitorTabEntry[]
  selectedRunId: string | null
  localTab: 'summary' | string | null
}): 'summary' | string {
  const { activeRuns, allTabRuns, selectedRunId, localTab } = params
  const validIds = new Set(allTabRuns.map((t) => t.run.run_id))
  if (selectedRunId && validIds.has(selectedRunId)) {
    return selectedRunId
  }
  if (localTab === 'summary') {
    return 'summary'
  }
  if (localTab && validIds.has(localTab)) {
    return localTab
  }
  if (activeRuns.length > 1) {
    return 'summary'
  }
  if (activeRuns.length === 1) {
    return activeRuns[0].run_id
  }
  return 'summary'
}

export function scopeLogsForMonitorTab(
  recentLogs: LogEntry[],
  isSummaryTab: boolean,
  activeRun: ActiveRunState | null,
): LogEntry[] {
  if (isSummaryTab || !activeRun) {
    return recentLogs
  }
  return recentLogs.filter((entry) => {
    if (entry.run_id) {
      return entry.run_id === activeRun.run_id
    }
    if (typeof entry.issue_number === 'number') {
      return entry.issue_number === activeRun.issue_number
    }
    return false
  })
}

export function mergeSummaryActivities(
  activeRuns: ActiveRunState[],
  limit = 80,
): MergedSummaryActivity[] {
  const items: MergedSummaryActivity[] = []
  for (const r of activeRuns) {
    for (const act of r.activities || []) {
      items.push({ item: act, issueNumber: r.issue_number, runId: r.run_id })
    }
  }
  items.sort((a, b) => Date.parse(b.item.timestamp) - Date.parse(a.item.timestamp))
  return items.slice(0, limit)
}

export function computeFleetMetrics(activeRuns: ActiveRunState[], nowMs: number): FleetMetrics {
  let combinedTps = 0
  let combinedTokens = 0
  let combinedCost = 0
  let attentionCount = 0
  for (const r of activeRuns) {
    const tp = r.throughput
    if (tp && tp.streaming_state === 'generating' && tp.current_tps > 0) {
      combinedTps += tp.current_tps
    } else if (tp && tp.last_tps > 0 && tp.streaming_state !== 'idle') {
      combinedTps += tp.last_tps
    }
    combinedTokens += uncachedTokenCount(r.usage)
    combinedCost += r.usage?.estimated_cost_usd ?? 0
    const idle = r.paused ? 0 : secondsSinceIso(r.last_activity_at || r.started_at, nowMs)
    if (
      r.rework_cycles > 0 ||
      r.current_stage === 'fallback_unblock' ||
      Boolean(r.fallback_reason) ||
      idle >= 180
    ) {
      attentionCount += 1
    }
  }
  return { combinedTps, combinedTokens, combinedCost, attentionCount }
}

export function formatSchedulerPill(
  status: SchedulerStatus | null | undefined,
  daemonRunning = true,
): {
  label: string
  tone: 'emerald' | 'amber' | 'slate'
  tooltip: string
} | null {
  if (!daemonRunning) {
    return {
      label: 'Auto-scheduler off',
      tone: 'slate',
      tooltip:
        'Automatic parallel scheduling only runs while the daemon is active. Start the daemon to schedule work automatically.',
    }
  }
  if (!status) return null
  const avgParts: string[] = []
  if (typeof status.rolling_gpu_pct === 'number') {
    avgParts.push(`GPU ${Math.round(status.rolling_gpu_pct)}% avg`)
  }
  if (typeof status.gpu_vram_pct === 'number') {
    avgParts.push(`VRAM ${Math.round(status.gpu_vram_pct)}%`)
  }
  if (typeof status.rolling_cpu_pct === 'number') {
    avgParts.push(`CPU ${Math.round(status.rolling_cpu_pct)}% avg`)
  }
  if (typeof status.ram_pct === 'number') {
    avgParts.push(`RAM ${Math.round(status.ram_pct)}%`)
  }
  const metricsStr = avgParts.length > 0 ? ` (${avgParts.join(' · ')})` : ''
  const tooltip = `${status.reason}${metricsStr} · ${status.window_seconds}s rolling window (${status.sample_count} samples)`

  if (status.admit_local) {
    return {
      label: `HW: Ready (${status.available_local_slots} local / ${status.available_slots} total)`,
      tone: 'emerald',
      tooltip,
    }
  }
  if (status.admit_non_gpu) {
    const why =
      status.bottleneck === 'gpu_util'
        ? 'GPU busy'
        : status.bottleneck === 'vram'
          ? 'VRAM high'
          : status.bottleneck === 'local_llm_slots'
            ? 'Local LLM cap'
            : status.bottleneck === 'cooldown'
              ? `Cooldown ${Math.ceil(status.cooldown_remaining_seconds)}s`
              : 'GPU gated'
    return {
      label: `HW: ${why} · Non-GPU open`,
      tone: 'amber',
      tooltip,
    }
  }
  const why =
    status.bottleneck === 'max_parallel'
      ? 'At max parallel'
      : status.bottleneck === 'cpu'
        ? 'CPU saturated'
        : status.bottleneck === 'ram'
          ? 'RAM high'
          : status.bottleneck === 'disabled'
            ? 'Serial mode'
            : 'Admission paused'
  return {
    label: `HW: ${why}`,
    tone: status.bottleneck === 'disabled' ? 'slate' : 'amber',
    tooltip,
  }
}
