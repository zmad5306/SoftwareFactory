import assert from 'node:assert/strict'
import test from 'node:test'
import {
  createHistoryNavigator,
  formatRouteUrl,
  normalizeRoute,
  parseRouteFromLocation,
  type AppRoute,
  type HistoryLike,
  type LocationLike,
  type PopStateTargetLike,
} from '../src/navigation.ts'

interface HistoryRecord {
  state: unknown
  url: string
}

class FakeBrowserHistory implements HistoryLike, LocationLike, PopStateTargetLike {
  entries: HistoryRecord[]
  cursor = 0
  backCalls = 0
  pushCalls = 0
  replaceCalls = 0
  private listeners = new Set<(ev: PopStateEvent) => void>()

  constructor(initialUrl = '/', initialState: unknown = null) {
    this.entries = [{ state: initialState, url: initialUrl }]
  }

  private currentParts(): URL {
    return new URL(this.entries[this.cursor].url, 'http://localhost:8420')
  }

  get state(): unknown {
    return this.entries[this.cursor].state
  }

  get pathname(): string {
    return this.currentParts().pathname
  }

  get search(): string {
    return this.currentParts().search
  }

  get url(): string {
    const parsed = this.currentParts()
    return `${parsed.pathname}${parsed.search}`
  }

  pushState(data: unknown, _unused: string, url?: string | URL | null): void {
    this.pushCalls += 1
    this.entries = this.entries.slice(0, this.cursor + 1)
    const nextUrl = url == null ? this.url : String(url)
    this.entries.push({ state: structuredClone(data), url: nextUrl })
    this.cursor = this.entries.length - 1
  }

  replaceState(data: unknown, _unused: string, url?: string | URL | null): void {
    this.replaceCalls += 1
    const nextUrl = url == null ? this.url : String(url)
    this.entries[this.cursor] = { state: structuredClone(data), url: nextUrl }
  }

  back(): void {
    this.backCalls += 1
    if (this.cursor <= 0) return
    this.cursor -= 1
    this.emitPopState()
  }

  forward(): void {
    if (this.cursor >= this.entries.length - 1) return
    this.cursor += 1
    this.emitPopState()
  }

  addEventListener(_type: 'popstate', listener: (ev: PopStateEvent) => void): void {
    this.listeners.add(listener)
  }

  removeEventListener(_type: 'popstate', listener: (ev: PopStateEvent) => void): void {
    this.listeners.delete(listener)
  }

  listenerCount(): number {
    return this.listeners.size
  }

  emitPopState(): void {
    const ev = { state: this.state } as PopStateEvent
    for (const listener of [...this.listeners]) {
      listener(ev)
    }
  }
}

test('parseRouteFromLocation and formatRouteUrl round-trip canonical routes', () => {
  assert.deepEqual(parseRouteFromLocation('/', ''), normalizeRoute({ view: 'dashboard' }))
  assert.equal(formatRouteUrl(normalizeRoute({ view: 'dashboard' })), '/')

  assert.deepEqual(
    parseRouteFromLocation('/dashboard/', '?issue=42'),
    normalizeRoute({ view: 'dashboard', issue: 42 }),
  )
  assert.equal(formatRouteUrl(normalizeRoute({ view: 'dashboard', issue: 42 })), '/?issue=42')

  assert.deepEqual(parseRouteFromLocation('/board/', '?issue=42'), normalizeRoute({ view: 'board', issue: 42 }))
  assert.equal(formatRouteUrl(normalizeRoute({ view: 'board', issue: 42 })), '/board?issue=42')

  assert.deepEqual(parseRouteFromLocation('/dependencies', ''), normalizeRoute({ view: 'dag' }))
  assert.equal(formatRouteUrl(normalizeRoute({ view: 'dag' })), '/dag')

  const historyRoute = parseRouteFromLocation('/history', '?run=run-123&event=9&issue=7')
  assert.deepEqual(
    historyRoute,
    normalizeRoute({ view: 'history', runId: 'run-123', eventId: 9, issue: 7 }),
  )
  assert.equal(formatRouteUrl(historyRoute), '/history?run=run-123&event=9&issue=7')

  const refineRoute = parseRouteFromLocation('/refine', '?session=sess-abc')
  assert.deepEqual(refineRoute, normalizeRoute({ view: 'refine', sessionId: 'sess-abc' }))
  assert.equal(formatRouteUrl(refineRoute), '/refine?session=sess-abc')

  const auditRoute = parseRouteFromLocation('/audit', '?audit=aud-99')
  assert.deepEqual(auditRoute, normalizeRoute({ view: 'audit', auditId: 'aud-99' }))
  assert.equal(formatRouteUrl(auditRoute), '/audit?audit=aud-99')

  // Monitor view supports ?run=<run_id> deep-linking for per-issue tabs while stripping ?event=
  const monitorRunRoute = parseRouteFromLocation('/monitor', '?run=run-42&event=5')
  assert.deepEqual(monitorRunRoute, normalizeRoute({ view: 'monitor', runId: 'run-42' }))
  assert.equal(formatRouteUrl(monitorRunRoute), '/monitor?run=run-42')
  assert.equal(formatRouteUrl(normalizeRoute({ view: 'monitor' })), '/monitor')

  // Fallback ?view= param and invalid/unknown values
  assert.deepEqual(parseRouteFromLocation('/', '?view=monitor'), normalizeRoute({ view: 'monitor' }))
  assert.deepEqual(
    parseRouteFromLocation('/unknown', '?issue=-5&run=abc&event=3'),
    normalizeRoute({ view: 'dashboard' }),
  )
  // event without run is stripped
  assert.deepEqual(
    parseRouteFromLocation('/history', '?event=12'),
    normalizeRoute({ view: 'history' }),
  )
})

test('browser Back and Forward restore previous views, issues, and runs without reloading', () => {
  const browser = new FakeBrowserHistory('/')
  const initial = parseRouteFromLocation(browser.pathname, browser.search)
  const nav = createHistoryNavigator(initial, {
    history: browser,
    location: browser,
    windowTarget: browser,
    getTitle: () => 'VibeFab',
  })

  const observed: AppRoute[] = []
  const unsub = nav.subscribe((r) => observed.push(r))
  nav.syncInitial(initial)

  assert.equal(browser.url, '/')
  assert.equal(browser.entries.length, 1)

  // Dashboard -> Issue #42 -> Issue #17 -> Run History (atomic close of issue drawer)
  nav.navigate({ issue: 42 })
  assert.equal(browser.url, '/?issue=42')

  // Duplicate navigation should not push another entry
  nav.navigate({ issue: 42 })
  assert.equal(browser.entries.length, 2)

  nav.navigate({ issue: 17 })
  assert.equal(browser.url, '/?issue=17')

  nav.navigate({
    view: 'history',
    runId: 'run-42',
    eventId: 3,
    issue: null,
    modal: null,
  })
  assert.equal(browser.url, '/history?run=run-42&event=3')
  assert.equal(browser.entries.length, 4)
  assert.equal(nav.getIndex(), 3)

  // Browser Back: history -> issue #17 -> issue #42 -> dashboard
  browser.back()
  assert.equal(browser.url, '/?issue=17')
  assert.equal(nav.getRoute().view, 'dashboard')
  assert.equal(nav.getRoute().issue, 17)
  assert.equal(nav.getIndex(), 2)

  browser.back()
  assert.equal(browser.url, '/?issue=42')
  assert.equal(nav.getRoute().issue, 42)
  assert.equal(nav.getIndex(), 1)

  browser.back()
  assert.equal(browser.url, '/')
  assert.equal(nav.getRoute().view, 'dashboard')
  assert.equal(nav.getRoute().issue, null)
  assert.equal(nav.getIndex(), 0)

  // Browser Forward restores exact state
  browser.forward()
  assert.equal(browser.url, '/?issue=42')
  assert.equal(nav.getRoute().issue, 42)

  browser.forward()
  browser.forward()
  assert.equal(browser.url, '/history?run=run-42&event=3')
  assert.equal(nav.getRoute().view, 'history')
  assert.equal(nav.getRoute().runId, 'run-42')
  assert.equal(nav.getRoute().eventId, 3)

  unsub()
  assert.equal(browser.listenerCount(), 0)
  assert.ok(observed.length >= 6)
})

test('modals close on browser Back, pop cleanly on closeModal, and replace when navigating out', () => {
  const browser = new FakeBrowserHistory('/')
  const initial = parseRouteFromLocation(browser.pathname, browser.search)
  const nav = createHistoryNavigator(initial, {
    history: browser,
    location: browser,
    windowTarget: browser,
    getTitle: () => 'VibeFab',
  })

  const unsub = nav.subscribe(() => {})
  nav.syncInitial(initial)

  // Navigate to Audit
  nav.navigate({ view: 'audit' })
  assert.equal(browser.url, '/audit')
  assert.equal(nav.getIndex(), 1)

  // Open notifications modal -> pushed at same URL
  nav.openModal('notifications')
  assert.equal(browser.url, '/audit')
  assert.equal(nav.getRoute().modal, 'notifications')
  assert.equal(nav.getIndex(), 2)
  assert.equal(nav.isEphemeralModal(), true)

  // Browser Back closes modal and returns to Audit (idx=1)
  browser.back()
  assert.equal(nav.getRoute().modal, null)
  assert.equal(nav.getRoute().view, 'audit')
  assert.equal(nav.getIndex(), 1)

  // Reopen modal, then dismiss via closeModal() (X button / Escape)
  nav.openModal('repos')
  assert.equal(nav.getRoute().modal, 'repos')
  assert.equal(nav.getIndex(), 2)

  const backBefore = browser.backCalls
  assert.equal(nav.closeModal(), true)
  // Double-click guard: second closeModal() is a no-op and does not call back() again
  assert.equal(nav.closeModal(), false)
  assert.equal(browser.backCalls, backBefore + 1)
  assert.equal(nav.getRoute().modal, null)
  assert.equal(nav.getIndex(), 1)

  // Next single browser Back immediately leaves Audit back to Dashboard!
  browser.back()
  assert.equal(nav.getRoute().view, 'dashboard')
  assert.equal(nav.getIndex(), 0)

  // Navigate to Audit -> open Notifications -> click "View #9" (replaces ephemeral modal entry)
  nav.navigate({ view: 'audit' })
  nav.openModal('notifications')
  nav.navigate(
    { view: 'board', issue: 9, modal: null },
    { replace: nav.isEphemeralModal() },
  )
  assert.equal(browser.url, '/board?issue=9')
  assert.equal(nav.getRoute().modal, null)
  assert.equal(nav.getIndex(), 2)

  // Pressing Back from #9 returns directly to Audit (skipping dismissed Notifications modal)
  browser.back()
  assert.equal(browser.url, '/audit')
  assert.equal(nav.getRoute().view, 'audit')
  assert.equal(nav.getRoute().modal, null)

  unsub()
})

test('syncInitial strips OAuth callback query params and preserves modal safely at idx 0', () => {
  const browser = new FakeBrowserHistory('/?github_app=connected&slug=my-app&issue=15')
  const initial = parseRouteFromLocation(browser.pathname, browser.search, 'github')
  const nav = createHistoryNavigator(initial, {
    history: browser,
    location: browser,
    windowTarget: browser,
    getTitle: () => 'VibeFab',
  })

  const unsub = nav.subscribe(() => {})
  nav.syncInitial(initial)

  // Strips github_app and slug, preserves canonical ?issue=15
  assert.equal(browser.url, '/?issue=15')
  assert.equal(nav.getRoute().modal, 'github')
  assert.equal(nav.getRoute().issue, 15)
  assert.equal(nav.getIndex(), 0)

  // Closing the initial GitHub callback modal must NOT call history.back() (would leave app!)
  assert.equal(nav.closeModal(), true)
  assert.equal(browser.backCalls, 0)
  assert.equal(nav.getRoute().modal, null)
  assert.equal(nav.getRoute().issue, 15)

  unsub()
})

test('handleBack steps back through in-app history and exits cleanly at root dashboard', () => {
  const browser = new FakeBrowserHistory('/audit')
  const initial = parseRouteFromLocation(browser.pathname, browser.search)
  const nav = createHistoryNavigator(initial, {
    history: browser,
    location: browser,
    windowTarget: browser,
    getTitle: () => 'VibeFab',
  })

  const unsub = nav.subscribe(() => {})
  nav.syncInitial(initial)

  // Navigate deeper from deep-linked /audit -> /refine?session=s1
  nav.navigate({ view: 'refine', sessionId: 's1' })
  assert.equal(nav.getIndex(), 1)

  // First handleBack pops in-app history via history.back()
  assert.equal(nav.handleBack(), true)
  assert.equal(nav.getRoute().view, 'audit')
  assert.equal(nav.getIndex(), 0)
  assert.equal(browser.backCalls, 1)

  // At idx=0 on /audit, handleBack falls back to dashboard via replaceState (never leaves app)
  assert.equal(nav.handleBack(), true)
  assert.equal(nav.getRoute().view, 'dashboard')
  assert.equal(browser.url, '/')
  assert.equal(browser.backCalls, 1)

  // At idx=0 on dashboard with no overlays, handleBack returns false so Android exits cleanly
  assert.equal(nav.handleBack(), false)

  unsub()
})

test('page reload preserves existing history idx in history.state', () => {
  const priorState = {
    __vibefab: true,
    idx: 4,
    route: normalizeRoute({ view: 'history', runId: 'run-77' }),
    ephemeralModal: false,
  }
  const browser = new FakeBrowserHistory('/history?run=run-77', priorState)
  const initial = parseRouteFromLocation(browser.pathname, browser.search)
  const nav = createHistoryNavigator(initial, {
    history: browser,
    location: browser,
    windowTarget: browser,
    getTitle: () => 'VibeFab',
  })

  nav.syncInitial(initial)
  assert.equal(nav.getIndex(), 4)
  assert.equal(nav.getRoute().view, 'history')
  assert.equal(nav.getRoute().runId, 'run-77')
})
