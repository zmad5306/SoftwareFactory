import assert from 'node:assert/strict'
import test from 'node:test'
import { createSseEventBatcher, type SseBatchFlush } from '../src/sseBatcher.ts'
import type { StreamEvent } from '../src/types.ts'

interface FakeTimer {
  id: number
  fn: () => void
  at: number
}

class FakeTimerClock {
  nowMs = 10_000
  private nextId = 1
  private timers = new Map<number, FakeTimer>()

  setTimeout = (fn: () => void, ms: number): ReturnType<typeof setTimeout> => {
    const id = this.nextId++
    this.timers.set(id, { id, fn, at: this.nowMs + ms })
    return id as unknown as ReturnType<typeof setTimeout>
  }

  clearTimeout = (id: ReturnType<typeof setTimeout>): void => {
    this.timers.delete(id as unknown as number)
  }

  advanceBy(ms: number): void {
    const target = this.nowMs + ms
    while (true) {
      let next: FakeTimer | null = null
      for (const t of this.timers.values()) {
        if (t.at <= target && (!next || t.at < next.at)) {
          next = t
        }
      }
      if (!next) break
      this.timers.delete(next.id)
      this.nowMs = next.at
      next.fn()
    }
    this.nowMs = target
  }

  pendingCount(): number {
    return this.timers.size
  }
}

test('coalesces burst of log, active_run, system_stats, refinement_event, and system_audit_event into one flush window', () => {
  const clock = new FakeTimerClock()
  const batches: SseBatchFlush[] = []
  const immediates: StreamEvent[] = []

  const batcher = createSseEventBatcher({
    flushIntervalMs: 150,
    onFlushBatch: (b) => batches.push(b),
    onImmediateEvent: (ev) => immediates.push(ev),
    setTimeoutFn: clock.setTimeout,
    clearTimeoutFn: clock.clearTimeout,
  })

  // Emit 10 logs, 4 active_run snapshots, 3 system_stats snapshots,
  // and concurrent refinement/audit events within 50ms.
  for (let i = 0; i < 10; i += 1) {
    batcher.push({
      type: 'log',
      timestamp: `2026-01-01T00:00:0${i}Z`,
      level: 'info',
      logger: 'vibefab',
      message: `line-${i}`,
    })
  }
  for (let step = 1; step <= 4; step += 1) {
    batcher.push({
      type: 'tool_call',
      active_run: { run_id: 'r1', issue_number: 42, current_step: step },
    })
  }
  for (let cpu = 20; cpu <= 60; cpu += 20) {
    batcher.push({
      type: 'system_stats',
      stats: { collected_at: `t-${cpu}`, cpu: { usage_percent: cpu } },
    })
  }
  batcher.push({
    type: 'refinement_event',
    session_id: 'sess-a',
    stage: 'grounding',
    kind: 'tool',
    label: 'read file 1',
    status: 'running',
    timestamp: '2026-01-01T00:00:01Z',
  })
  batcher.push({
    type: 'refinement_event',
    session_id: 'sess-a',
    stage: 'grounding',
    kind: 'tool',
    label: 'read file 2',
    status: 'ok',
    timestamp: '2026-01-01T00:00:02Z',
  })
  batcher.push({
    type: 'refinement_event',
    session_id: 'sess-b',
    stage: 'slicing',
    kind: 'tool',
    label: 'draft story',
    status: 'running',
    timestamp: '2026-01-01T00:00:03Z',
  })
  batcher.push({
    type: 'system_audit_event',
    audit_id: 'audit-1',
    kind: 'tool',
    label: 'scan crates',
    status: 'running',
    timestamp: '2026-01-01T00:00:04Z',
  })

  assert.equal(batches.length, 0, 'should not flush synchronously before interval elapses')
  assert.equal(immediates.length, 0)
  assert.equal(batcher.hasPending(), true)
  assert.equal(clock.pendingCount(), 1)

  clock.advanceBy(149)
  assert.equal(batches.length, 0)

  clock.advanceBy(1)
  assert.equal(batches.length, 1, 'all events in window coalesce into one flush')
  assert.equal(batcher.hasPending(), false)

  const [batch] = batches
  assert.equal(batch.logs.length, 10)
  assert.equal(batch.logs[0].message, 'line-0')
  assert.equal(batch.logs[9].message, 'line-9')
  assert.equal(batch.hasActiveRunUpdate, true)
  assert.equal((batch.latestActiveRun as unknown as { current_step: number }).current_step, 4)
  assert.equal(
    (batch.latestSystemStats as unknown as { collected_at: string }).collected_at,
    't-60',
  )
  assert.deepEqual(
    batch.refinementEventsById['sess-a'].map((a) => a.label),
    ['read file 1', 'read file 2'],
  )
  assert.deepEqual(
    batch.refinementEventsById['sess-b'].map((a) => a.label),
    ['draft story'],
  )
  assert.deepEqual(
    batch.auditEventsById['audit-1'].map((a) => a.label),
    ['scan crates'],
  )
})

test('critical state transitions fire immediately and preserve causal ordering with pending deltas', () => {
  const clock = new FakeTimerClock()
  const timeline: string[] = []

  const batcher = createSseEventBatcher({
    flushIntervalMs: 150,
    onFlushBatch: (b) => {
      if (b.hasActiveRunUpdate) timeline.push('flush:active_run')
      if (Object.keys(b.refinementEventsById).length > 0) timeline.push('flush:refinement_event')
      if (b.logs.length > 0) timeline.push(`flush:logs:${b.logs.length}`)
    },
    onImmediateEvent: (ev) => {
      timeline.push(`immediate:${ev.type}`)
    },
    setTimeoutFn: clock.setTimeout,
    clearTimeoutFn: clock.clearTimeout,
  })

  // Queue an active_run update, then receive run_finished + worker_state before 150ms
  batcher.push({
    type: 'tool_call',
    active_run: { run_id: 'r1', issue_number: 7 },
  })
  batcher.push({ type: 'run_finished', summary: { issue_number: 7 } })
  batcher.push({ type: 'worker_state', worker_state: 'idle' })

  assert.deepEqual(timeline, [
    'flush:active_run',
    'immediate:run_finished',
    'immediate:worker_state',
  ])

  // Queue refinement_event, then receive refinement_session_updated
  timeline.length = 0
  batcher.push({
    type: 'refinement_event',
    session_id: 's1',
    stage: 'grounding',
    label: 'step 1',
  })
  batcher.push({
    type: 'refinement_session_updated',
    session_id: 's1',
    session: { id: 's1' },
  })
  assert.deepEqual(timeline, [
    'flush:refinement_event',
    'immediate:refinement_session_updated',
  ])

  // Independent critical events fire immediately without waiting for timer
  timeline.length = 0
  batcher.push({ type: 'log', message: 'buffered-log' })
  batcher.push({ type: 'notification', notification: { id: 1 } })
  batcher.push({ type: 'profile_switched', active_profile: 'frontier' })
  batcher.push({ type: 'board_updated' })
  assert.deepEqual(timeline, [
    'immediate:notification',
    'immediate:profile_switched',
    'immediate:board_updated',
  ])

  clock.advanceBy(150)
  assert.deepEqual(timeline, [
    'immediate:notification',
    'immediate:profile_switched',
    'immediate:board_updated',
    'flush:logs:1',
  ])
})

test('snapshot and repo_switched discard older pending buffered deltas before firing immediately', () => {
  const clock = new FakeTimerClock()
  const batches: SseBatchFlush[] = []
  const immediates: StreamEvent[] = []

  const batcher = createSseEventBatcher({
    flushIntervalMs: 150,
    onFlushBatch: (b) => batches.push(b),
    onImmediateEvent: (ev) => immediates.push(ev),
    setTimeoutFn: clock.setTimeout,
    clearTimeoutFn: clock.clearTimeout,
  })

  batcher.push({ type: 'log', message: 'stale-repo-log' })
  batcher.push({ type: 'refinement_event', session_id: 'old', label: 'stale' })
  batcher.push({ type: 'repo_switched', target_repo: 'acme/new-repo' })

  assert.equal(batches.length, 0)
  assert.equal(immediates.length, 1)
  assert.equal(immediates[0].type, 'repo_switched')
  assert.equal(batcher.hasPending(), false)

  clock.advanceBy(500)
  assert.equal(batches.length, 0, 'stale events must never flush after repo_switched')

  // Same for snapshot
  batcher.push({ type: 'tool_call', active_run: { run_id: 'stale' } })
  batcher.push({ type: 'snapshot', runtime: { worker_state: 'idle' } })
  clock.advanceBy(500)
  assert.equal(batches.length, 0)
  assert.equal(immediates.length, 2)
  assert.equal(immediates[1].type, 'snapshot')
})

test('dispose cancels pending timer and ignores subsequent events', () => {
  const clock = new FakeTimerClock()
  const batches: SseBatchFlush[] = []
  const immediates: StreamEvent[] = []

  const batcher = createSseEventBatcher({
    flushIntervalMs: 150,
    onFlushBatch: (b) => batches.push(b),
    onImmediateEvent: (ev) => immediates.push(ev),
    setTimeoutFn: clock.setTimeout,
    clearTimeoutFn: clock.clearTimeout,
  })

  batcher.push({ type: 'log', message: 'before-dispose' })
  assert.equal(clock.pendingCount(), 1)
  batcher.dispose()
  assert.equal(clock.pendingCount(), 0)

  batcher.push({ type: 'worker_state', worker_state: 'running' })
  clock.advanceBy(500)
  assert.equal(batches.length, 0)
  assert.equal(immediates.length, 0)
})

test('coalesces concurrent updates per run_id without overwriting other active runs', () => {
  const clock = new FakeTimerClock()
  const batches: SseBatchFlush[] = []
  const immediates: StreamEvent[] = []

  const batcher = createSseEventBatcher({
    flushIntervalMs: 150,
    onFlushBatch: (b) => batches.push(b),
    onImmediateEvent: (ev) => immediates.push(ev),
    setTimeoutFn: clock.setTimeout,
    clearTimeoutFn: clock.clearTimeout,
  })

  batcher.push({
    type: 'tool_call',
    active_run: { run_id: 'run-a', issue_number: 10, current_step: 1 },
  })
  batcher.push({
    type: 'tool_call',
    active_run: { run_id: 'run-b', issue_number: 20, current_step: 2 },
  })
  batcher.push({
    type: 'tool_call',
    active_run: { run_id: 'run-a', issue_number: 10, current_step: 5 },
  })
  batcher.push({
    type: 'scheduler_status',
    scheduler_status: {
      admit_local: false,
      admit_non_gpu: true,
      available_slots: 2,
      available_local_slots: 0,
      bottleneck: 'gpu_util',
      reason: 'GPU rolling avg 84% > 80%',
      rolling_gpu_pct: 84,
      gpu_vram_pct: 62,
      rolling_cpu_pct: 35,
      ram_pct: 48,
      sample_count: 12,
      window_seconds: 30,
      active_runs: 2,
      active_local_llm_workers: 2,
      max_parallel_issues: 4,
      max_local_llm_workers: 2,
      cooldown_remaining_seconds: 0,
      has_gpu: true,
    },
  })

  clock.advanceBy(150)
  assert.equal(batches.length, 1)
  const [batch] = batches
  assert.equal(batch.hasActiveRunUpdate, true)
  assert.deepEqual(Object.keys(batch.activeRunsById).sort(), ['run-a', 'run-b'])
  assert.equal(
    (batch.activeRunsById['run-a'] as unknown as { current_step: number }).current_step,
    5,
  )
  assert.equal(
    (batch.activeRunsById['run-b'] as unknown as { current_step: number }).current_step,
    2,
  )
  assert.equal(batch.latestSchedulerStatus?.bottleneck, 'gpu_util')
  assert.equal(batch.latestSchedulerStatus?.admit_non_gpu, true)
  assert.equal(immediates.length, 0)
})

test('run_finished flushes all pending per-run_id updates before firing immediately', () => {
  const clock = new FakeTimerClock()
  const events: string[] = []

  const batcher = createSseEventBatcher({
    flushIntervalMs: 150,
    onFlushBatch: (b) => {
      events.push(`flush:${Object.keys(b.activeRunsById).sort().join(',')}`)
    },
    onImmediateEvent: (ev) => {
      events.push(`immediate:${ev.type}:${ev.run_id ?? ''}`)
    },
    setTimeoutFn: clock.setTimeout,
    clearTimeoutFn: clock.clearTimeout,
  })

  batcher.push({
    type: 'tool_call',
    active_run: { run_id: 'run-1', issue_number: 101, current_step: 3 },
  })
  batcher.push({
    type: 'tool_call',
    active_run: { run_id: 'run-2', issue_number: 102, current_step: 7 },
  })
  batcher.push({
    type: 'run_finished',
    run_id: 'run-1',
    summary: { run_id: 'run-1', issue_number: 101 },
  })

  assert.deepEqual(events, ['flush:run-1,run-2', 'immediate:run_finished:run-1'])
})

test('captures authoritative active_run_ids from system_stats and heartbeat and prunes stale buffered updates', () => {
  const clock = new FakeTimerClock()
  const batches: SseBatchFlush[] = []
  const immediates: StreamEvent[] = []

  const batcher = createSseEventBatcher({
    flushIntervalMs: 150,
    onFlushBatch: (b) => batches.push(b),
    onImmediateEvent: (ev) => immediates.push(ev),
    setTimeoutFn: clock.setTimeout,
    clearTimeoutFn: clock.clearTimeout,
  })

  // Stale active_run update for run-124 arrives, then system_stats reports only run-127 is active
  batcher.push({
    type: 'stage_update',
    active_run: { run_id: 'run-124', issue_number: 124, current_stage: 'merge' },
  })
  batcher.push({
    type: 'stage_update',
    active_run: { run_id: 'run-127', issue_number: 127, current_stage: 'build' },
  })
  batcher.push({
    type: 'system_stats',
    stats: { collected_at: 't-1' },
    active_run_ids: ['run-127'],
  })

  clock.advanceBy(150)
  assert.equal(batches.length, 1)
  assert.equal(immediates.length, 0)
  assert.deepEqual(batches[0].latestActiveRunIds, ['run-127'])
  assert.deepEqual(Object.keys(batches[0].activeRunsById), ['run-127'])

  // Heartbeat with active_run_ids schedules reconciliation flush cleanly; bare heartbeat is a no-op
  batcher.push({ type: 'heartbeat', timestamp: '2027-01-02T18:00:00Z' })
  assert.equal(batcher.hasPending(), false)

  batcher.push({
    type: 'heartbeat',
    timestamp: '2027-01-02T18:00:05Z',
    active_run_ids: [],
  })
  assert.equal(batcher.hasPending(), true)
  clock.advanceBy(150)
  assert.equal(batches.length, 2)
  assert.deepEqual(batches[1].latestActiveRunIds, [])
  assert.equal(immediates.length, 0)
})

