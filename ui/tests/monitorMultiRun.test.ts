import assert from 'node:assert/strict'
import test from 'node:test'
import {
  buildMonitorTabEntries,
  computeFleetMetrics,
  formatSchedulerPill,
  getRunTabTone,
  mergeSummaryActivities,
  reconcileActiveRuns,
  resolveMonitorEffectiveTab,
  scopeLogsForMonitorTab,
} from '../src/monitorState.ts'
import {
  getActiveRuns,
  type ActiveRunState,
  type CompletedMonitorRun,
  type LogEntry,
  type RuntimeState,
  type SchedulerStatus,
} from '../src/types.ts'

function makeRun(overrides: Partial<ActiveRunState> = {}): ActiveRunState {
  return {
    run_id: 'run-1',
    issue_number: 101,
    issue_title: 'Implement parallel worktree locking',
    branch_name: 'factory/issue-101',
    is_rework: false,
    profile: 'local-qwen4',
    current_stage: 'build',
    rework_cycles: 0,
    max_rework_cycles: 3,
    max_tokens: 1_000_000,
    max_cost_usd: 2.0,
    usage: {
      prompt_tokens: 10_000,
      cached_tokens: 2_000,
      completion_tokens: 2_000,
      estimated_cost_usd: 0.12,
    },
    started_at: '2027-01-01T12:00:00Z',
    last_activity_at: '2027-01-01T12:00:30Z',
    stages: [],
    rework_events: [],
    activities: [],
    ...overrides,
  }
}

test('getActiveRuns prefers active_runs array and falls back to legacy single active_run', () => {
  const runA = makeRun({ run_id: 'run-a', issue_number: 10 })
  const runB = makeRun({ run_id: 'run-b', issue_number: 20 })
  const baseRuntime: RuntimeState = {
    worker_state: 'running',
    active_run: runA,
    last_run: null,
    last_error: null,
    daemon: {
      running: false,
      interval_seconds: 60,
      profile: 'local',
      polls: 0,
      completed_runs: 0,
      started_at: null,
      next_poll_at: null,
    },
    recent_logs: [],
  }

  // Legacy single active_run fallback
  assert.deepEqual(
    getActiveRuns(baseRuntime).map((r) => r.run_id),
    ['run-a'],
  )

  // Multi-run array takes precedence (including explicit empty array)
  assert.deepEqual(
    getActiveRuns({ ...baseRuntime, active_runs: [runA, runB] }).map((r) => r.run_id),
    ['run-a', 'run-b'],
  )
  assert.deepEqual(getActiveRuns({ ...baseRuntime, active_runs: [] }), [])
})

test('resolveMonitorEffectiveTab handles 0, 1, multiple active runs, user selection, and completed tabs', () => {
  const run1 = makeRun({ run_id: 'run-1', issue_number: 101 })
  const run2 = makeRun({ run_id: 'run-2', issue_number: 102 })

  // 0 active runs -> summary standby
  assert.equal(
    resolveMonitorEffectiveTab({
      activeRuns: [],
      allTabRuns: [],
      selectedRunId: null,
      localTab: null,
    }),
    'summary',
  )

  // 1 active run -> defaults to that run's tab
  assert.equal(
    resolveMonitorEffectiveTab({
      activeRuns: [run1],
      allTabRuns: buildMonitorTabEntries([run1], {}),
      selectedRunId: null,
      localTab: null,
    }),
    'run-1',
  )

  // 1 active run, user explicitly selected Summary -> respects Summary
  assert.equal(
    resolveMonitorEffectiveTab({
      activeRuns: [run1],
      allTabRuns: buildMonitorTabEntries([run1], {}),
      selectedRunId: null,
      localTab: 'summary',
    }),
    'summary',
  )

  // Multiple active runs -> defaults to Summary
  const multiTabs = buildMonitorTabEntries([run1, run2], {})
  assert.equal(
    resolveMonitorEffectiveTab({
      activeRuns: [run1, run2],
      allTabRuns: multiTabs,
      selectedRunId: null,
      localTab: null,
    }),
    'summary',
  )

  // Multiple active runs + deep-link selectedRunId -> opens specific issue tab directly
  assert.equal(
    resolveMonitorEffectiveTab({
      activeRuns: [run1, run2],
      allTabRuns: multiTabs,
      selectedRunId: 'run-2',
      localTab: null,
    }),
    'run-2',
  )

  // Completed run stays open while retained in completedRuns until dismissed
  const completedRun1: CompletedMonitorRun = {
    run_id: 'run-1',
    run: run1,
    finished_at: '2027-01-01T12:05:00Z',
    summary: {
      run_id: 'run-1',
      issue_number: 101,
      issue_title: run1.issue_title,
      is_rework: false,
      final_status: 'status:done',
      branch_name: run1.branch_name,
      pr_number: 55,
      pr_url: 'https://github.com/org/repo/pull/55',
      rework_cycles: 0,
      usage: run1.usage,
      reason: 'Merged',
      started_at: run1.started_at,
      finished_at: '2027-01-01T12:05:00Z',
    },
  }
  const tabsAfterFinish = buildMonitorTabEntries([run2], { 'run-1': completedRun1 })
  assert.equal(tabsAfterFinish.length, 2)
  assert.equal(
    resolveMonitorEffectiveTab({
      activeRuns: [run2],
      allTabRuns: tabsAfterFinish,
      selectedRunId: 'run-1',
      localTab: 'run-1',
    }),
    'run-1',
  )

  // After user dismisses the completed tab, selection gracefully falls back
  const tabsAfterDismiss = buildMonitorTabEntries([run2], {})
  assert.equal(
    resolveMonitorEffectiveTab({
      activeRuns: [run2],
      allTabRuns: tabsAfterDismiss,
      selectedRunId: 'run-1',
      localTab: 'run-1',
    }),
    'run-2',
  )
})

test('scopeLogsForMonitorTab and mergeSummaryActivities enforce strict per-run isolation vs merged summary', () => {
  const run1 = makeRun({
    run_id: 'run-1',
    issue_number: 101,
    activities: [
      {
        timestamp: '2027-01-01T12:00:10Z',
        role: 'dev',
        kind: 'tool',
        label: 'run_tests',
        status: 'ok',
      },
    ],
  })
  const run2 = makeRun({
    run_id: 'run-2',
    issue_number: 102,
    activities: [
      {
        timestamp: '2027-01-01T12:00:25Z',
        role: 'review',
        kind: 'llm',
        label: 'review_diff',
        status: 'ok',
      },
    ],
  })

  const logs: LogEntry[] = [
    {
      timestamp: '2027-01-01T12:00:01Z',
      level: 'info',
      logger: 'vibefab',
      message: 'msg-run-1',
      run_id: 'run-1',
      issue_number: 101,
    },
    {
      timestamp: '2027-01-01T12:00:02Z',
      level: 'info',
      logger: 'vibefab',
      message: 'msg-run-2',
      run_id: 'run-2',
      issue_number: 102,
    },
    {
      timestamp: '2027-01-01T12:00:03Z',
      level: 'info',
      logger: 'vibefab',
      message: 'msg-daemon-global',
      run_id: null,
    },
  ]

  // Summary tab sees all logs and merged activities sorted newest first
  assert.equal(scopeLogsForMonitorTab(logs, true, null).length, 3)
  const merged = mergeSummaryActivities([run1, run2])
  assert.deepEqual(
    merged.map((m) => [m.issueNumber, m.item.label]),
    [
      [102, 'review_diff'],
      [101, 'run_tests'],
    ],
  )

  // Issue tab sees strictly its own run_id logs
  assert.deepEqual(
    scopeLogsForMonitorTab(logs, false, run1).map((l) => l.message),
    ['msg-run-1'],
  )
  assert.deepEqual(
    scopeLogsForMonitorTab(logs, false, run2).map((l) => l.message),
    ['msg-run-2'],
  )
})

test('computeFleetMetrics, getRunTabTone, and formatSchedulerPill reflect fleet health accurately', () => {
  const nowMs = Date.parse('2027-01-01T12:05:00Z')
  const healthy = makeRun({
    run_id: 'run-1',
    issue_number: 1,
    last_activity_at: '2027-01-01T12:04:50Z',
    throughput: {
      streaming_state: 'generating',
      current_tps: 42.5,
      last_tps: 40,
      avg_tps: 38,
      peak_tps: 50,
      sample_count: 3,
      total_completion_tokens: 1000,
      total_generation_seconds: 25,
    },
    usage: {
      prompt_tokens: 12_000,
      cached_tokens: 2_000,
      completion_tokens: 3_000,
      estimated_cost_usd: 0.1,
    },
  })
  const reworkAndStale = makeRun({
    run_id: 'run-2',
    issue_number: 2,
    rework_cycles: 1,
    last_activity_at: '2027-01-01T12:01:00Z', // 240s idle -> crimson
    throughput: {
      streaming_state: 'generating',
      current_tps: 31.0,
      last_tps: 31,
      avg_tps: 30,
      peak_tps: 35,
      sample_count: 2,
      total_completion_tokens: 500,
      total_generation_seconds: 15,
    },
    usage: {
      prompt_tokens: 6_000,
      cached_tokens: 1_000,
      completion_tokens: 1_000,
      estimated_cost_usd: 0.25,
    },
  })

  assert.equal(getRunTabTone(healthy, nowMs), 'running')
  assert.equal(getRunTabTone(reworkAndStale, nowMs), 'crimson')

  const metrics = computeFleetMetrics([healthy, reworkAndStale], nowMs)
  assert.equal(metrics.combinedTps, 73.5)
  assert.equal(metrics.combinedTokens, 13_000 + 6_000)
  assert.ok(Math.abs(metrics.combinedCost - 0.35) < 1e-6)
  assert.equal(metrics.attentionCount, 1)

  const status: SchedulerStatus = {
    admit_local: false,
    admit_non_gpu: true,
    available_slots: 2,
    available_local_slots: 0,
    bottleneck: 'gpu_util',
    reason: 'GPU 30s rolling avg 85% > 80%',
    rolling_gpu_pct: 85,
    gpu_vram_pct: 64,
    rolling_cpu_pct: 42,
    ram_pct: 51,
    sample_count: 12,
    window_seconds: 30,
    active_runs: 2,
    active_local_llm_workers: 2,
    max_parallel_issues: 4,
    max_local_llm_workers: 2,
    cooldown_remaining_seconds: 0,
    has_gpu: true,
  }
  const pill = formatSchedulerPill(status, true)
  assert.ok(pill)
  assert.equal(pill.tone, 'amber')
  assert.match(pill.label, /GPU busy.*Non-GPU open/)
  assert.match(pill.tooltip, /GPU 85% avg/)

  const stoppedPill = formatSchedulerPill(status, false)
  assert.ok(stoppedPill)
  assert.equal(stoppedPill.tone, 'slate')
  assert.equal(stoppedPill.label, 'Auto-scheduler off')
  assert.match(stoppedPill.tooltip, /only runs while the daemon is active/i)
})

test('individually paused runs stay amber even when paused > 180s and do not trip idle attention', () => {
  const nowMs = Date.parse('2027-01-01T12:10:00Z')
  const longPaused = makeRun({
    run_id: 'run-paused-1',
    issue_number: 114,
    paused: true,
    pause_requested: true,
    paused_at: '2027-01-01T12:00:00Z',
    last_activity_at: '2027-01-01T12:00:00Z', // 600s since last activity while paused
  })
  assert.equal(getRunTabTone(longPaused, nowMs), 'amber')
  const metrics = computeFleetMetrics([longPaused], nowMs)
  assert.equal(metrics.attentionCount, 0)
})

test('reconcileActiveRuns prunes ghost runs and reports missing server-active run IDs', () => {
  const ghostMerge = makeRun({
    run_id: 'issue-124-run-1',
    issue_number: 124,
    current_stage: 'merge',
  })
  const liveBuild = makeRun({
    run_id: 'issue-127-run-1',
    issue_number: 127,
    current_stage: 'build',
  })

  // In-sync state produces no changes and no missing runs
  const synced = reconcileActiveRuns([ghostMerge, liveBuild], ['issue-124-run-1', 'issue-127-run-1'])
  assert.equal(synced.changed, false)
  assert.deepEqual(synced.removedRuns, [])
  assert.deepEqual(synced.missingRunIds, [])
  assert.equal(synced.nextRuns.length, 2)

  // Server finished issue-124-run-1 and started rework issue-124-run-2 while client missed events
  const drifted = reconcileActiveRuns(
    [ghostMerge, liveBuild],
    ['issue-127-run-1', 'issue-124-run-2'],
  )
  assert.equal(drifted.changed, true)
  assert.deepEqual(
    drifted.removedRuns.map((r) => r.run_id),
    ['issue-124-run-1'],
  )
  assert.deepEqual(
    drifted.nextRuns.map((r) => r.run_id),
    ['issue-127-run-1'],
  )
  assert.deepEqual(drifted.missingRunIds, ['issue-124-run-2'])

  // Empty authoritative list prunes all client runs cleanly
  const allCleared = reconcileActiveRuns([ghostMerge, liveBuild], [])
  assert.equal(allCleared.changed, true)
  assert.deepEqual(allCleared.nextRuns, [])
  assert.equal(allCleared.removedRuns.length, 2)
  assert.deepEqual(allCleared.missingRunIds, [])
})
