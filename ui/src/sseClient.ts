import type { StreamEvent } from './types'

const EVENT_SOURCE_CONNECTING = 0
const EVENT_SOURCE_OPEN = 1
const EVENT_SOURCE_CLOSED = 2

export interface EventSourceLike {
  readonly readyState: number
  onopen: ((ev: Event) => unknown) | null
  onmessage: ((ev: MessageEvent) => unknown) | null
  onerror: ((ev: Event) => unknown) | null
  close: () => void
}

export interface EventTargetLike {
  addEventListener: (type: string, listener: EventListenerOrEventListenerObject) => void
  removeEventListener: (type: string, listener: EventListenerOrEventListenerObject) => void
}

export interface DocumentLike extends EventTargetLike {
  readonly visibilityState: DocumentVisibilityState
}

export interface SseClientEnvironment {
  createEventSource?: (url: string) => EventSourceLike
  now?: () => number
  random?: () => number
  setTimeout?: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>
  clearTimeout?: (id: ReturnType<typeof setTimeout>) => void
  setInterval?: (fn: () => void, ms: number) => ReturnType<typeof setInterval>
  clearInterval?: (id: ReturnType<typeof setInterval>) => void
  windowTarget?: EventTargetLike | null
  documentTarget?: DocumentLike | null
  isOnline?: () => boolean
}

export interface SubscribeEventsOptions {
  url?: string
  onEvent: (event: StreamEvent) => void
  onStatusChange?: (connected: boolean) => void
  onReconnect?: (reason: string) => void
  initialRetryDelayMs?: number
  maxRetryDelayMs?: number
  connectTimeoutMs?: number
  staleTimeoutMs?: number
  staleOnResumeMs?: number
  watchdogIntervalMs?: number
  sleepJumpThresholdMs?: number
  minReconnectGapMs?: number
  env?: SseClientEnvironment
}

export interface EventSubscription {
  unsubscribe: () => void
  reconnectNow: (reason?: string) => void
}

export function createSseSubscription(options: SubscribeEventsOptions): EventSubscription {
  const {
    url = '/api/stream',
    onEvent,
    onStatusChange,
    onReconnect,
    initialRetryDelayMs = 1000,
    maxRetryDelayMs = 15000,
    connectTimeoutMs = 10000,
    staleTimeoutMs = 20000,
    staleOnResumeMs = 10000,
    watchdogIntervalMs = 3000,
    sleepJumpThresholdMs = 10000,
    minReconnectGapMs = 1500,
    env = {},
  } = options

  const now = env.now ?? (() => Date.now())
  const random = env.random ?? (() => Math.random())
  const setTimeoutFn =
    env.setTimeout ?? ((fn: () => void, ms: number) => globalThis.setTimeout(fn, ms))
  const clearTimeoutFn =
    env.clearTimeout ?? ((id: ReturnType<typeof setTimeout>) => globalThis.clearTimeout(id))
  const setIntervalFn =
    env.setInterval ?? ((fn: () => void, ms: number) => globalThis.setInterval(fn, ms))
  const clearIntervalFn =
    env.clearInterval ?? ((id: ReturnType<typeof setInterval>) => globalThis.clearInterval(id))
  const createEventSource =
    env.createEventSource ?? ((targetUrl: string) => new EventSource(targetUrl))
  const windowTarget =
    env.windowTarget !== undefined
      ? env.windowTarget
      : typeof window !== 'undefined'
        ? window
        : null
  const documentTarget =
    env.documentTarget !== undefined
      ? env.documentTarget
      : typeof document !== 'undefined'
        ? document
        : null
  const isOnline =
    env.isOnline ??
    (() => (typeof navigator === 'undefined' ? true : navigator.onLine !== false))

  let disposed = false
  let source: EventSourceLike | null = null
  let connected = false
  let hasNotifiedStatus = false
  let hasConnectedOnce = false
  let needsResyncOnConnect = false
  let pendingReconnectReason = 'reconnect'
  let retryAttempt = 0
  let retryTimer: ReturnType<typeof setTimeout> | null = null
  let connectTimer: ReturnType<typeof setTimeout> | null = null
  let watchdogTimer: ReturnType<typeof setInterval> | null = null
  let lastActivityAt = now()
  let lastWatchdogTickAt = now()
  let lastConnectStartedAt = 0
  let sawOffline = false

  const clearRetryTimer = () => {
    if (retryTimer !== null) {
      clearTimeoutFn(retryTimer)
      retryTimer = null
    }
  }

  const clearConnectTimer = () => {
    if (connectTimer !== null) {
      clearTimeoutFn(connectTimer)
      connectTimer = null
    }
  }

  const setConnected = (next: boolean) => {
    if (hasNotifiedStatus && connected === next) return
    hasNotifiedStatus = true
    connected = next
    onStatusChange?.(next)
  }

  const closeSource = () => {
    clearConnectTimer()
    if (!source) return
    const current = source
    source = null
    current.onopen = null
    current.onmessage = null
    current.onerror = null
    try {
      current.close()
    } catch {
      // ignore close errors on already-terminated sources
    }
  }

  const scheduleRetry = (reason: string) => {
    if (disposed || retryTimer !== null) return
    needsResyncOnConnect = true
    pendingReconnectReason = reason
    const exponent = Math.min(retryAttempt, 6)
    const baseDelay = Math.min(maxRetryDelayMs, initialRetryDelayMs * 2 ** exponent)
    const jitterMultiplier = 0.8 + random() * 0.4
    const delayMs = Math.max(250, Math.round(baseDelay * jitterMultiplier))
    retryAttempt += 1
    retryTimer = setTimeoutFn(() => {
      retryTimer = null
      openStream(reason)
    }, delayMs)
  }

  const openStream = (reason: string) => {
    if (disposed) return
    clearRetryTimer()
    closeSource()

    lastConnectStartedAt = now()
    let nextSource: EventSourceLike
    try {
      nextSource = createEventSource(url)
    } catch {
      setConnected(false)
      scheduleRetry(reason)
      return
    }

    source = nextSource
    let sourceOpened = false

    const markHealthy = () => {
      if (sourceOpened) return
      sourceOpened = true
      clearConnectTimer()
      lastActivityAt = now()
      retryAttempt = 0
      sawOffline = false
      const shouldResync = hasConnectedOnce || needsResyncOnConnect
      const resyncReason = pendingReconnectReason
      hasConnectedOnce = true
      needsResyncOnConnect = false
      setConnected(true)
      if (shouldResync) {
        onReconnect?.(resyncReason)
      }
    }

    connectTimer = setTimeoutFn(() => {
      connectTimer = null
      if (disposed || source !== nextSource || sourceOpened) return
      closeSource()
      setConnected(false)
      scheduleRetry('connect-timeout')
    }, connectTimeoutMs)

    nextSource.onopen = () => {
      if (disposed || source !== nextSource) return
      markHealthy()
    }

    nextSource.onmessage = (msg) => {
      if (disposed || source !== nextSource) return
      lastActivityAt = now()
      if (!sourceOpened) {
        markHealthy()
      }
      try {
        const parsed = JSON.parse(String(msg.data)) as StreamEvent
        if (parsed && (parsed.type !== 'heartbeat' || Array.isArray(parsed.active_run_ids))) {
          onEvent(parsed)
        }
      } catch {
        // ignore malformed messages
      }
    }

    nextSource.onerror = () => {
      if (disposed || source !== nextSource) return
      closeSource()
      setConnected(false)
      needsResyncOnConnect = true
      scheduleRetry('stream-error')
    }
  }

  const reconnectNow = (reason = 'manual', force = true) => {
    if (disposed) return
    const currentNow = now()
    const isConnecting =
      source !== null && !connected && source.readyState === EVENT_SOURCE_CONNECTING
    if (!force && isConnecting && currentNow - lastConnectStartedAt < minReconnectGapMs) {
      needsResyncOnConnect = true
      pendingReconnectReason = reason
      return
    }
    retryAttempt = 0
    needsResyncOnConnect = true
    pendingReconnectReason = reason
    lastWatchdogTickAt = currentNow
    clearRetryTimer()
    closeSource()
    setConnected(false)
    openStream(reason)
  }

  const handleResumeCheck = (reason: string, alwaysReconnect = false) => {
    if (disposed) return
    const ageMs = now() - lastActivityAt
    const notOpen = !source || source.readyState !== EVENT_SOURCE_OPEN
    if (alwaysReconnect || !connected || notOpen || ageMs > staleOnResumeMs) {
      reconnectNow(reason, false)
    }
  }

  const onOnline = () => {
    if (disposed) return
    const shouldReconnect =
      sawOffline ||
      !connected ||
      !source ||
      source.readyState !== EVENT_SOURCE_OPEN ||
      now() - lastActivityAt > 5000
    sawOffline = false
    if (shouldReconnect) {
      reconnectNow('network-online', true)
    }
  }

  const onOffline = () => {
    if (disposed) return
    sawOffline = true
    needsResyncOnConnect = true
    pendingReconnectReason = 'network-offline'
  }

  const onVisibilityChange = () => {
    if (disposed) return
    if (documentTarget?.visibilityState === 'visible') {
      lastWatchdogTickAt = now()
      handleResumeCheck('visibility-visible', false)
    }
  }

  const onPageShow = (ev: Event) => {
    if (disposed) return
    lastWatchdogTickAt = now()
    const persisted = 'persisted' in ev && Boolean((ev as PageTransitionEvent).persisted)
    handleResumeCheck(persisted ? 'pageshow-persisted' : 'pageshow', persisted)
  }

  const onFocus = () => {
    if (disposed) return
    handleResumeCheck('window-focus', false)
  }

  const onPageResume = () => {
    if (disposed) return
    lastWatchdogTickAt = now()
    reconnectNow('page-resume', false)
  }

  const runWatchdog = () => {
    if (disposed) return
    const currentNow = now()
    const tickDelta = currentNow - lastWatchdogTickAt
    lastWatchdogTickAt = currentNow

    const isHidden = documentTarget?.visibilityState === 'hidden'

    // Detect OS sleep/wake via wall-clock jump when tab is visible
    // (closing a laptop lid on an active foreground tab often skips visibilitychange).
    if (!isHidden && tickDelta > sleepJumpThresholdMs) {
      reconnectNow('sleep-wake', true)
      return
    }

    // Recover if offline paused retries and connectivity came back without an 'online' event.
    if (!source && retryTimer === null && isOnline()) {
      reconnectNow('online-recovered', false)
      return
    }

    // Tear down half-open / zombie sockets that stopped delivering events or heartbeats.
    if (source && connected && currentNow - lastActivityAt > staleTimeoutMs) {
      reconnectNow('stream-stale', true)
      return
    }

    // Recover if the underlying EventSource transitioned to CLOSED silently.
    if (source && source.readyState === EVENT_SOURCE_CLOSED) {
      reconnectNow('stream-closed', true)
    }
  }

  windowTarget?.addEventListener('online', onOnline)
  windowTarget?.addEventListener('offline', onOffline)
  windowTarget?.addEventListener('pageshow', onPageShow)
  windowTarget?.addEventListener('focus', onFocus)
  documentTarget?.addEventListener('visibilitychange', onVisibilityChange)
  documentTarget?.addEventListener('resume', onPageResume)

  watchdogTimer = setIntervalFn(runWatchdog, watchdogIntervalMs)

  openStream('initial')

  return {
    unsubscribe: () => {
      if (disposed) return
      disposed = true
      clearRetryTimer()
      closeSource()
      if (watchdogTimer !== null) {
        clearIntervalFn(watchdogTimer)
        watchdogTimer = null
      }
      windowTarget?.removeEventListener('online', onOnline)
      windowTarget?.removeEventListener('offline', onOffline)
      windowTarget?.removeEventListener('pageshow', onPageShow)
      windowTarget?.removeEventListener('focus', onFocus)
      documentTarget?.removeEventListener('visibilitychange', onVisibilityChange)
      documentTarget?.removeEventListener('resume', onPageResume)
    },
    reconnectNow: (reason = 'manual') => {
      reconnectNow(reason, true)
    },
  }
}
