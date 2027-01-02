import assert from 'node:assert/strict'
import test from 'node:test'
import {
  createSseSubscription,
  type DocumentLike,
  type EventSourceLike,
  type EventTargetLike,
} from '../src/sseClient.ts'
import type { StreamEvent } from '../src/types.ts'

class FakeEventTarget implements EventTargetLike {
  private listeners = new Map<string, Set<EventListenerOrEventListenerObject>>()

  addEventListener(type: string, listener: EventListenerOrEventListenerObject): void {
    let set = this.listeners.get(type)
    if (!set) {
      set = new Set()
      this.listeners.set(type, set)
    }
    set.add(listener)
  }

  removeEventListener(type: string, listener: EventListenerOrEventListenerObject): void {
    this.listeners.get(type)?.delete(listener)
  }

  dispatch(type: string, extra?: Record<string, unknown>): void {
    const ev = { type, ...extra } as unknown as Event
    for (const listener of [...(this.listeners.get(type) ?? [])]) {
      if (typeof listener === 'function') {
        listener(ev)
      } else {
        listener.handleEvent(ev)
      }
    }
  }

  listenerCount(type?: string): number {
    if (type) return this.listeners.get(type)?.size ?? 0
    let total = 0
    for (const set of this.listeners.values()) total += set.size
    return total
  }
}

class FakeDocument extends FakeEventTarget implements DocumentLike {
  visibilityState: DocumentVisibilityState = 'visible'
}

class FakeEventSource implements EventSourceLike {
  readonly url: string
  readyState = 0
  closed = false
  onopen: ((ev: Event) => unknown) | null = null
  onmessage: ((ev: MessageEvent) => unknown) | null = null
  onerror: ((ev: Event) => unknown) | null = null

  constructor(url: string) {
    this.url = url
  }

  emitOpen(): void {
    this.readyState = 1
    this.onopen?.({ type: 'open' } as Event)
  }

  emitMessage(payload: unknown): void {
    this.readyState = 1
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent)
  }

  emitError(nextReadyState = 2): void {
    this.readyState = nextReadyState
    this.onerror?.({ type: 'error' } as Event)
  }

  close(): void {
    this.closed = true
    this.readyState = 2
  }
}

interface ScheduledTimer {
  id: number
  fn: () => void
  at: number
  intervalMs: number | null
  cleared: boolean
}

class FakeClock {
  nowMs = 1_000_000
  private nextId = 1
  private timers = new Map<number, ScheduledTimer>()

  now = (): number => this.nowMs

  setTimeout = (fn: () => void, ms: number): ReturnType<typeof setTimeout> => {
    const id = this.nextId++
    this.timers.set(id, { id, fn, at: this.nowMs + ms, intervalMs: null, cleared: false })
    return id as unknown as ReturnType<typeof setTimeout>
  }

  clearTimeout = (id: ReturnType<typeof setTimeout>): void => {
    const t = this.timers.get(id as unknown as number)
    if (t) {
      t.cleared = true
      this.timers.delete(t.id)
    }
  }

  setInterval = (fn: () => void, ms: number): ReturnType<typeof setInterval> => {
    const id = this.nextId++
    this.timers.set(id, { id, fn, at: this.nowMs + ms, intervalMs: ms, cleared: false })
    return id as unknown as ReturnType<typeof setInterval>
  }

  clearInterval = (id: ReturnType<typeof setInterval>): void => {
    this.clearTimeout(id as unknown as ReturnType<typeof setTimeout>)
  }

  /** Advance clock smoothly, firing due timers in chronological order. */
  advance(ms: number): void {
    const target = this.nowMs + ms
    while (true) {
      let earliest: ScheduledTimer | null = null
      for (const timer of this.timers.values()) {
        if (!timer.cleared && timer.at <= target) {
          if (!earliest || timer.at < earliest.at) {
            earliest = timer
          }
        }
      }
      if (!earliest) break
      this.nowMs = earliest.at
      if (earliest.intervalMs !== null) {
        earliest.at = this.nowMs + earliest.intervalMs
      } else {
        this.timers.delete(earliest.id)
      }
      earliest.fn()
    }
    this.nowMs = target
  }

  /** Simulate OS sleep: jump wall clock forward at once, then fire overdue timers once. */
  sleepJump(ms: number): void {
    this.nowMs += ms
    const due = [...this.timers.values()]
      .filter((t) => !t.cleared && t.at <= this.nowMs)
      .sort((a, b) => a.at - b.at)
    for (const timer of due) {
      if (timer.cleared || !this.timers.has(timer.id)) continue
      if (timer.intervalMs !== null) {
        timer.at = this.nowMs + timer.intervalMs
      } else {
        this.timers.delete(timer.id)
      }
      timer.fn()
    }
  }

  activeTimerCount(): number {
    return this.timers.size
  }
}

function createHarness(overrides?: Partial<Parameters<typeof createSseSubscription>[0]>) {
  const clock = new FakeClock()
  const win = new FakeEventTarget()
  const doc = new FakeDocument()
  const sources: FakeEventSource[] = []
  const events: StreamEvent[] = []
  const statuses: boolean[] = []
  const reconnects: string[] = []
  let online = true

  const sub = createSseSubscription({
    url: '/api/stream',
    onEvent: (ev) => events.push(ev),
    onStatusChange: (connected) => statuses.push(connected),
    onReconnect: (reason) => reconnects.push(reason),
    env: {
      createEventSource: (url) => {
        const s = new FakeEventSource(url)
        sources.push(s)
        return s
      },
      now: clock.now,
      random: () => 0.5, // deterministic jitter multiplier = 1.0
      setTimeout: clock.setTimeout,
      clearTimeout: clock.clearTimeout,
      setInterval: clock.setInterval,
      clearInterval: clock.clearInterval,
      windowTarget: win,
      documentTarget: doc,
      isOnline: () => online,
    },
    ...overrides,
  })

  return {
    clock,
    win,
    doc,
    sources,
    events,
    statuses,
    reconnects,
    setOnline: (v: boolean) => {
      online = v
    },
    sub,
  }
}

test('initial connect forwards app events, ignores heartbeats, and skips initial onReconnect', () => {
  const h = createHarness()
  assert.equal(h.sources.length, 1)

  h.sources[0].emitOpen()
  assert.deepEqual(h.statuses, [true])
  assert.deepEqual(h.reconnects, [])

  h.sources[0].emitMessage({ type: 'heartbeat', timestamp: '2026-01-01T00:00:00Z' })
  h.sources[0].emitMessage({ type: 'snapshot', runtime: { worker_state: 'idle' } })

  assert.equal(h.events.length, 1)
  assert.equal(h.events[0].type, 'snapshot')

  h.sub.unsubscribe()
  assert.equal(h.sources[0].closed, true)
  assert.equal(h.clock.activeTimerCount(), 0)
  assert.equal(h.win.listenerCount(), 0)
  assert.equal(h.doc.listenerCount(), 0)
})

test('stream error closes permanently-CLOSED EventSource, retries with exponential backoff, and resyncs on reconnect', () => {
  const h = createHarness({ initialRetryDelayMs: 1000, maxRetryDelayMs: 15000 })
  h.sources[0].emitOpen()

  // First failure: browser transitions EventSource to CLOSED (readyState=2)
  h.sources[0].emitError(2)
  assert.equal(h.sources[0].closed, true)
  assert.deepEqual(h.statuses, [true, false])

  // Backoff attempt #1 = 1000ms
  h.clock.advance(999)
  assert.equal(h.sources.length, 1)
  h.clock.advance(1)
  assert.equal(h.sources.length, 2)

  // Second failure -> backoff attempt #2 = 2000ms
  h.sources[1].emitError(2)
  h.clock.advance(1999)
  assert.equal(h.sources.length, 2)
  h.clock.advance(1)
  assert.equal(h.sources.length, 3)

  // Recovery succeeds
  h.sources[2].emitOpen()
  assert.deepEqual(h.statuses, [true, false, true])
  assert.deepEqual(h.reconnects, ['stream-error'])

  h.sub.unsubscribe()
})

test('foreground laptop sleep/wake wall-clock jump tears down zombie OPEN EventSource and reconnects immediately', () => {
  const h = createHarness({
    watchdogIntervalMs: 3000,
    sleepJumpThresholdMs: 10000,
  })
  h.sources[0].emitOpen()
  h.sources[0].emitMessage({ type: 'system_stats', stats: {} })

  // Laptop sleeps for 15 minutes while tab stays foreground (visibilityState === 'visible').
  // Browser leaves EventSource in OPEN (readyState=1) zombie state with no onerror.
  h.clock.sleepJump(15 * 60 * 1000)

  assert.equal(h.sources[0].closed, true)
  assert.equal(h.sources.length, 2)
  assert.deepEqual(h.statuses, [true, false])

  h.sources[1].emitOpen()
  assert.deepEqual(h.statuses, [true, false, true])
  assert.deepEqual(h.reconnects, ['sleep-wake'])

  h.sub.unsubscribe()
})

test('hidden background tab timer throttling does NOT spuriously reconnect healthy stream', () => {
  const h = createHarness({
    watchdogIntervalMs: 3000,
    sleepJumpThresholdMs: 10000,
    staleTimeoutMs: 20000,
  })
  h.sources[0].emitOpen()
  h.doc.visibilityState = 'hidden'

  // Simulate Chrome throttling setInterval to 60s in a background tab while stream stays alive
  h.clock.nowMs += 58_000
  h.sources[0].emitMessage({ type: 'heartbeat' })
  h.clock.sleepJump(2_000)

  // Stream should remain untouched
  assert.equal(h.sources.length, 1)
  assert.equal(h.sources[0].closed, false)
  assert.deepEqual(h.reconnects, [])

  // Switching back to the healthy tab should also NOT reconnect
  h.doc.visibilityState = 'visible'
  h.doc.dispatch('visibilitychange')
  assert.equal(h.sources.length, 1)
  assert.equal(h.sources[0].closed, false)

  h.sub.unsubscribe()
})

test('returning to hidden tab after laptop sleep detects stale zombie stream and reconnects', () => {
  const h = createHarness({ staleOnResumeMs: 10000 })
  h.sources[0].emitOpen()
  h.doc.visibilityState = 'hidden'

  // Laptop slept for 10 minutes while tab was hidden — no messages arrived
  h.clock.nowMs += 10 * 60 * 1000
  h.doc.visibilityState = 'visible'
  h.doc.dispatch('visibilitychange')

  assert.equal(h.sources[0].closed, true)
  assert.equal(h.sources.length, 2)
  h.sources[1].emitOpen()
  assert.deepEqual(h.reconnects, ['visibility-visible'])

  h.sub.unsubscribe()
})

test('silent half-open TCP stream without sleep jump or onerror is caught by staleness watchdog', () => {
  const h = createHarness({
    watchdogIntervalMs: 3000,
    staleTimeoutMs: 20000,
    sleepJumpThresholdMs: 10000,
  })
  h.sources[0].emitOpen()
  h.sources[0].emitMessage({ type: 'heartbeat' })

  // Advance normally without any further messages/heartbeats
  h.clock.advance(21_000)
  assert.equal(h.sources[0].closed, true)
  assert.equal(h.sources.length, 2)

  h.sources[1].emitOpen()
  assert.deepEqual(h.reconnects, ['stream-stale'])

  h.sub.unsubscribe()
})

test('network online event cancels backoff timer and reconnects immediately, while offline preserves live local streams', () => {
  const h = createHarness({ initialRetryDelayMs: 1000, maxRetryDelayMs: 15000 })
  h.sources[0].emitOpen()

  // Browser fires offline — active localhost stream is NOT torn down prematurely
  h.setOnline(false)
  h.win.dispatch('offline')
  assert.equal(h.sources[0].closed, false)

  // Now simulate remote stream failing into long backoff
  h.sources[0].emitError(2)
  h.clock.advance(1000) // retry #1 -> sources[1]
  h.sources[1].emitError(2)
  h.clock.advance(2000) // retry #2 -> sources[2]
  h.sources[2].emitError(2) // next retry scheduled 4000ms away

  // Wi-Fi comes back 100ms later: online event should reconnect immediately without waiting 4000ms
  h.clock.advance(100)
  h.setOnline(true)
  h.win.dispatch('online')
  assert.equal(h.sources.length, 4)

  h.sources[3].emitOpen()
  assert.deepEqual(h.reconnects, ['network-online'])

  h.sub.unsubscribe()
})

test('hung CONNECTING attempt times out and retries cleanly', () => {
  const h = createHarness({ connectTimeoutMs: 5000, initialRetryDelayMs: 1000 })
  assert.equal(h.sources.length, 1)

  // First EventSource hangs in CONNECTING forever (e.g. half-up Wi-Fi right after wake)
  h.clock.advance(5000)
  assert.equal(h.sources[0].closed, true)

  h.clock.advance(1000)
  assert.equal(h.sources.length, 2)
  h.sources[1].emitOpen()
  assert.deepEqual(h.statuses, [false, true])
  assert.deepEqual(h.reconnects, ['connect-timeout'])

  h.sub.unsubscribe()
})

test('wake-up burst (focus + visibilitychange + watchdog) does not thrash fresh reconnect', () => {
  const h = createHarness({
    watchdogIntervalMs: 3000,
    sleepJumpThresholdMs: 10000,
    staleOnResumeMs: 10000,
    minReconnectGapMs: 1500,
  })
  h.sources[0].emitOpen()

  // Simulate wake after 2 minutes: focus fires, then visibilitychange, then watchdog 100ms later
  h.clock.nowMs += 120_000
  h.win.dispatch('focus')
  assert.equal(h.sources.length, 2)

  h.doc.dispatch('visibilitychange')
  assert.equal(h.sources.length, 2)

  h.clock.advance(100)
  assert.equal(h.sources.length, 2)

  h.sources[1].emitOpen()
  assert.deepEqual(h.reconnects, ['visibility-visible'])

  h.sub.unsubscribe()
})

test('pageshow persisted (bfcache) and manual reconnectNow trigger immediate recovery', () => {
  const h = createHarness()
  h.sources[0].emitOpen()

  h.win.dispatch('pageshow', { persisted: true })
  assert.equal(h.sources[0].closed, true)
  assert.equal(h.sources.length, 2)
  h.sources[1].emitOpen()
  assert.deepEqual(h.reconnects, ['pageshow-persisted'])

  h.sub.reconnectNow('manual')
  assert.equal(h.sources[1].closed, true)
  assert.equal(h.sources.length, 3)
  h.sources[2].emitOpen()
  assert.deepEqual(h.reconnects, ['pageshow-persisted', 'manual'])

  h.sub.unsubscribe()
})

test('forwards heartbeats carrying active_run_ids while ignoring bare heartbeats', () => {
  const h = createHarness()
  h.sources[0].emitOpen()

  h.sources[0].emitMessage({ type: 'heartbeat', timestamp: '2027-01-02T18:00:00Z' })
  assert.equal(h.events.length, 0)

  h.sources[0].emitMessage({
    type: 'heartbeat',
    timestamp: '2027-01-02T18:00:05Z',
    active_run_ids: ['run-127'],
  })
  assert.equal(h.events.length, 1)
  assert.equal(h.events[0].type, 'heartbeat')
  assert.deepEqual(h.events[0].active_run_ids, ['run-127'])

  h.sub.unsubscribe()
})
