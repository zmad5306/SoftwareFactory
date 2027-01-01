export type ActiveView = 'dashboard' | 'refine' | 'audit' | 'board' | 'dag' | 'monitor' | 'history'

export type ActiveModal = 'repos' | 'github' | 'skills' | 'notifications' | null

export interface AppRoute {
  view: ActiveView
  issue: number | null
  runId: string | null
  eventId: number | null
  sessionId: string | null
  auditId: string | null
  modal: ActiveModal
}

export interface HistoryEntryState {
  __vibefab: true
  idx: number
  route: AppRoute
  ephemeralModal?: boolean
}

export interface LocationLike {
  readonly pathname: string
  readonly search: string
}

export interface HistoryLike {
  readonly state: unknown
  pushState: (data: unknown, unused: string, url?: string | URL | null) => void
  replaceState: (data: unknown, unused: string, url?: string | URL | null) => void
  back: () => void
}

export interface PopStateTargetLike {
  addEventListener: (type: 'popstate', listener: (ev: PopStateEvent) => void) => void
  removeEventListener: (type: 'popstate', listener: (ev: PopStateEvent) => void) => void
}

export interface NavigationEnvironment {
  history?: HistoryLike | null
  location?: LocationLike | null
  windowTarget?: PopStateTargetLike | null
  getTitle?: () => string
}

export interface NavigateOptions {
  replace?: boolean
  ephemeralModal?: boolean
}

export interface HistoryNavigator {
  getRoute: () => AppRoute
  getIndex: () => number
  isEphemeralModal: () => boolean
  syncInitial: (initialRoute: AppRoute) => AppRoute
  navigate: (nextRoute: Partial<AppRoute>, opts?: NavigateOptions) => AppRoute
  openModal: (modal: Exclude<ActiveModal, null>) => AppRoute
  closeModal: () => boolean
  handleBack: () => boolean
  subscribe: (listener: (route: AppRoute) => void) => () => void
}

const VALID_VIEWS: ReadonlySet<string> = new Set<ActiveView>([
  'dashboard',
  'refine',
  'audit',
  'board',
  'dag',
  'monitor',
  'history',
])

const VALID_MODALS: ReadonlySet<string> = new Set<Exclude<ActiveModal, null>>([
  'repos',
  'github',
  'skills',
  'notifications',
])

function parsePositiveInt(raw: unknown): number | null {
  if (typeof raw === 'number') {
    return Number.isInteger(raw) && raw > 0 ? raw : null
  }
  if (typeof raw === 'string') {
    const trimmed = raw.trim()
    if (!/^\d+$/.test(trimmed)) return null
    const parsed = Number.parseInt(trimmed, 10)
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null
  }
  return null
}

function parseNonEmptyString(raw: unknown): string | null {
  if (typeof raw !== 'string') return null
  const trimmed = raw.trim()
  return trimmed.length > 0 ? trimmed : null
}

export function parseActiveView(raw: unknown): ActiveView {
  if (typeof raw !== 'string') return 'dashboard'
  const normalized = raw.trim().toLowerCase()
  if (normalized === 'dependencies') return 'dag'
  if (VALID_VIEWS.has(normalized)) return normalized as ActiveView
  return 'dashboard'
}

export function parseActiveModal(raw: unknown): ActiveModal {
  if (typeof raw !== 'string') return null
  const normalized = raw.trim().toLowerCase()
  return VALID_MODALS.has(normalized) ? (normalized as Exclude<ActiveModal, null>) : null
}

export function normalizeRoute(input: Partial<AppRoute> | null | undefined): AppRoute {
  const view = parseActiveView(input?.view)
  const issue = parsePositiveInt(input?.issue)
  const runId = view === 'history' || view === 'monitor' ? parseNonEmptyString(input?.runId) : null
  const eventId = view === 'history' && runId !== null ? parsePositiveInt(input?.eventId) : null
  const sessionId = view === 'refine' ? parseNonEmptyString(input?.sessionId) : null
  const auditId = view === 'audit' ? parseNonEmptyString(input?.auditId) : null
  const modal = parseActiveModal(input?.modal)

  return {
    view,
    issue,
    runId,
    eventId,
    sessionId,
    auditId,
    modal,
  }
}

export function routesEqual(a: AppRoute, b: AppRoute): boolean {
  return (
    a.view === b.view &&
    a.issue === b.issue &&
    a.runId === b.runId &&
    a.eventId === b.eventId &&
    a.sessionId === b.sessionId &&
    a.auditId === b.auditId &&
    a.modal === b.modal
  )
}

export function parseRouteFromLocation(
  pathname: string,
  search: string,
  modalOverride: ActiveModal = null,
): AppRoute {
  const params = new URLSearchParams(search)
  const trimmedPath = pathname.replace(/\/+$/, '') || '/'
  const firstSegment = trimmedPath.split('/').filter(Boolean)[0]?.toLowerCase() ?? ''

  let view: ActiveView = 'dashboard'
  if (firstSegment === '' || firstSegment === 'dashboard') {
    const queryView = params.get('view')
    view = queryView ? parseActiveView(queryView) : 'dashboard'
  } else {
    view = parseActiveView(firstSegment)
  }

  return normalizeRoute({
    view,
    issue: parsePositiveInt(params.get('issue')),
    runId: parseNonEmptyString(params.get('run')),
    eventId: parsePositiveInt(params.get('event')),
    sessionId: parseNonEmptyString(params.get('session')),
    auditId: parseNonEmptyString(params.get('audit')),
    modal: modalOverride,
  })
}

export function formatRouteUrl(route: AppRoute): string {
  const normalized = normalizeRoute(route)
  const pathname = normalized.view === 'dashboard' ? '/' : `/${normalized.view}`
  const params = new URLSearchParams()

  if (normalized.view === 'history' && normalized.runId) {
    params.set('run', normalized.runId)
    if (normalized.eventId !== null) {
      params.set('event', String(normalized.eventId))
    }
  } else if (normalized.view === 'monitor' && normalized.runId) {
    params.set('run', normalized.runId)
  } else if (normalized.view === 'refine' && normalized.sessionId) {
    params.set('session', normalized.sessionId)
  } else if (normalized.view === 'audit' && normalized.auditId) {
    params.set('audit', normalized.auditId)
  }

  if (normalized.issue !== null) {
    params.set('issue', String(normalized.issue))
  }

  const query = params.toString()
  return query ? `${pathname}?${query}` : pathname
}

export function parseHistoryState(raw: unknown): HistoryEntryState | null {
  if (!raw || typeof raw !== 'object') return null
  const candidate = raw as Partial<HistoryEntryState>
  if (candidate.__vibefab !== true) return null
  if (typeof candidate.idx !== 'number' || !Number.isInteger(candidate.idx) || candidate.idx < 0) {
    return null
  }
  if (!candidate.route || typeof candidate.route !== 'object') return null
  return {
    __vibefab: true,
    idx: candidate.idx,
    route: normalizeRoute(candidate.route),
    ephemeralModal: Boolean(candidate.ephemeralModal),
  }
}

export function createHistoryNavigator(
  initialRoute: AppRoute,
  env: NavigationEnvironment = {},
): HistoryNavigator {
  const historyApi: HistoryLike | null =
    env.history !== undefined
      ? env.history
      : typeof window !== 'undefined'
        ? window.history
        : null
  const locationApi: LocationLike | null =
    env.location !== undefined
      ? env.location
      : typeof window !== 'undefined'
        ? window.location
        : null
  const windowTarget: PopStateTargetLike | null =
    env.windowTarget !== undefined
      ? env.windowTarget
      : typeof window !== 'undefined'
        ? window
        : null
  const getTitle =
    env.getTitle ?? (() => (typeof document !== 'undefined' ? document.title : 'VibeFab'))

  const existingState = parseHistoryState(historyApi?.state)
  let currentRoute = normalizeRoute(initialRoute)
  let currentIdx = existingState ? existingState.idx : 0
  let currentEphemeralModal =
    existingState && currentRoute.modal !== null ? Boolean(existingState.ephemeralModal) : false

  const listeners = new Set<(route: AppRoute) => void>()

  const notify = () => {
    for (const listener of [...listeners]) {
      listener(currentRoute)
    }
  }

  const buildEntry = (
    route: AppRoute,
    idx: number,
    ephemeralModal: boolean,
  ): HistoryEntryState => ({
    __vibefab: true,
    idx,
    route,
    ephemeralModal,
  })

  const syncInitial = (route: AppRoute): AppRoute => {
    const normalized = normalizeRoute(route)
    const liveState = parseHistoryState(historyApi?.state)
    currentIdx = liveState ? liveState.idx : currentIdx
    currentRoute = normalized
    currentEphemeralModal =
      liveState && normalized.modal !== null ? Boolean(liveState.ephemeralModal) : false

    historyApi?.replaceState(
      buildEntry(currentRoute, currentIdx, currentEphemeralModal),
      getTitle(),
      formatRouteUrl(currentRoute),
    )
    return currentRoute
  }

  const navigate = (nextPartial: Partial<AppRoute>, opts?: NavigateOptions): AppRoute => {
    const merged = normalizeRoute({
      ...currentRoute,
      ...nextPartial,
    })
    const replace = Boolean(opts?.replace)
    const nextEphemeralModal =
      opts?.ephemeralModal !== undefined ? Boolean(opts.ephemeralModal) : false

    if (
      routesEqual(currentRoute, merged) &&
      (!replace || currentEphemeralModal === nextEphemeralModal)
    ) {
      return currentRoute
    }

    currentRoute = merged
    currentEphemeralModal = merged.modal !== null ? nextEphemeralModal : false

    if (replace) {
      historyApi?.replaceState(
        buildEntry(currentRoute, currentIdx, currentEphemeralModal),
        getTitle(),
        formatRouteUrl(currentRoute),
      )
    } else {
      currentIdx += 1
      historyApi?.pushState(
        buildEntry(currentRoute, currentIdx, currentEphemeralModal),
        getTitle(),
        formatRouteUrl(currentRoute),
      )
    }

    notify()
    return currentRoute
  }

  const openModal = (modal: Exclude<ActiveModal, null>): AppRoute => {
    if (currentRoute.modal === modal) return currentRoute
    const alreadyInModal = currentRoute.modal !== null
    return navigate(
      { modal },
      {
        replace: alreadyInModal,
        ephemeralModal: alreadyInModal ? currentEphemeralModal : true,
      },
    )
  }

  const closeModal = (): boolean => {
    if (currentRoute.modal === null) return false
    if (currentEphemeralModal && currentIdx > 0 && historyApi) {
      currentRoute = normalizeRoute({ ...currentRoute, modal: null })
      currentEphemeralModal = false
      notify()
      historyApi.back()
      return true
    }
    navigate({ modal: null }, { replace: true, ephemeralModal: false })
    return true
  }

  const handleBack = (): boolean => {
    if (currentIdx > 0 && historyApi) {
      historyApi.back()
      return true
    }
    if (currentRoute.modal !== null) {
      navigate({ modal: null }, { replace: true, ephemeralModal: false })
      return true
    }
    if (currentRoute.issue !== null) {
      navigate({ issue: null }, { replace: true, ephemeralModal: false })
      return true
    }
    if (currentRoute.view !== 'dashboard') {
      navigate(
        {
          view: 'dashboard',
          issue: null,
          runId: null,
          eventId: null,
          sessionId: null,
          auditId: null,
          modal: null,
        },
        { replace: true, ephemeralModal: false },
      )
      return true
    }
    return false
  }

  const onPopState = (ev: PopStateEvent) => {
    const parsedState = parseHistoryState(ev.state ?? historyApi?.state)
    if (parsedState) {
      currentIdx = parsedState.idx
      currentRoute = parsedState.route
      currentEphemeralModal =
        parsedState.route.modal !== null && Boolean(parsedState.ephemeralModal)
    } else if (locationApi) {
      currentIdx = 0
      currentRoute = parseRouteFromLocation(locationApi.pathname, locationApi.search)
      currentEphemeralModal = false
    } else {
      return
    }
    notify()
  }

  const subscribe = (listener: (route: AppRoute) => void): (() => void) => {
    if (listeners.size === 0) {
      windowTarget?.addEventListener('popstate', onPopState)
    }
    listeners.add(listener)
    return () => {
      listeners.delete(listener)
      if (listeners.size === 0) {
        windowTarget?.removeEventListener('popstate', onPopState)
      }
    }
  }

  return {
    getRoute: () => currentRoute,
    getIndex: () => currentIdx,
    isEphemeralModal: () => currentEphemeralModal,
    syncInitial,
    navigate,
    openModal,
    closeModal,
    handleBack,
    subscribe,
  }
}
