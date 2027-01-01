import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import { api } from './api'
import type { HumanSummaryResult, SummarizerStatus, SummaryKind } from './types'

export type SummaryDisplayMode = 'plain' | 'raw'

export interface SummaryEntry {
  status: 'idle' | 'loading' | 'ready' | 'passthrough' | 'deferred' | 'disabled' | 'error'
  summary: string
  bullets: string[]
  fallback: string
  fallbackBullets: string[]
  model: string
  cached: boolean
  error?: string
}

interface PendingGenerateJob {
  localKey: string
  text: string
  kind: SummaryKind
  context: string
  force: boolean
  regenerate: boolean
}

interface PendingLookupJob {
  localKey: string
  text: string
  kind: SummaryKind
  context: string
}

interface SummaryContextValue {
  mode: SummaryDisplayMode
  setMode: (mode: SummaryDisplayMode) => void
  toggleMode: () => void
  workerBusy: boolean
  summarizerStatus: SummarizerStatus | null
  getEntry: (localKey: string) => SummaryEntry | undefined
  requestSummary: (
    localKey: string,
    text: string,
    kind: SummaryKind,
    context?: string,
  ) => void
  forceSummarize: (
    localKey: string,
    text: string,
    kind: SummaryKind,
    context?: string,
    regenerate?: boolean,
  ) => void
}

const STORAGE_KEY = 'vf-summary-display-mode'

function readInitialMode(): SummaryDisplayMode {
  try {
    const saved = window.localStorage.getItem(STORAGE_KEY)
    if (saved === 'raw' || saved === 'plain') return saved
  } catch {
    // ignore storage errors
  }
  return 'plain'
}

/** Fast non-cryptographic hash for client-side in-memory keying. */
export function makeSummaryLocalKey(text: string, kind: SummaryKind, context = ''): string {
  const input = `${kind}\n${context.trim()}\n${text.trim()}`
  let h1 = 0xdeadbeef ^ input.length
  let h2 = 0x41c6ce57 ^ input.length
  for (let i = 0; i < input.length; i++) {
    const ch = input.charCodeAt(i)
    h1 = Math.imul(h1 ^ ch, 2654435761)
    h2 = Math.imul(h2 ^ ch, 1597334677)
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909)
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909)
  return `${kind}:${(h2 >>> 0).toString(16)}${(h1 >>> 0).toString(16)}:${input.length}`
}

/** Synchronous instant fallback preview so raw HTML comments/JSON never flash before API returns. */
export function quickCleanPreview(rawText: string, maxLen = 200): string {
  const trimmed = (rawText || '').trim()
  if (!trimmed) return ''

  let working = trimmed
  // If JSON object/array, pull out human-meaningful summary fields instead of showing braces.
  if (working.startsWith('{') || working.startsWith('[')) {
    try {
      const parsed = JSON.parse(working)
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        const obj = parsed as Record<string, unknown>
        const picked =
          (typeof obj.summary === 'string' && obj.summary) ||
          (typeof obj.plan_summary === 'string' && obj.plan_summary) ||
          (typeof obj.rationale === 'string' && obj.rationale) ||
          (typeof obj.reason === 'string' && obj.reason) ||
          (typeof obj.message === 'string' && obj.message) ||
          (typeof obj.decision === 'string' && `Decision: ${obj.decision}`) ||
          ''
        if (picked) {
          working = picked
        }
      } else if (Array.isArray(parsed)) {
        for (let i = parsed.length - 1; i >= 0; i--) {
          const entry = parsed[i]
          if (
            entry &&
            typeof entry === 'object' &&
            (entry as Record<string, unknown>).role === 'assistant' &&
            typeof (entry as Record<string, unknown>).content === 'string'
          ) {
            working = (entry as Record<string, unknown>).content as string
            break
          }
        }
      }
    } catch {
      // not valid JSON, fall through to text cleaning
    }
  }

  working = working
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/<think>[\s\S]*?<\/think>/gi, '')
    .replace(/```[a-zA-Z0-9_-]*\n?|```/g, '')
    .replace(/^\s*>\s*\[![A-Z]+\]\s*$/gm, '')
    .replace(/^\s*#{1,6}\s+/gm, '')
    .replace(/^\s*>\s?/gm, '')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/\*\*([^*]+)\*\*|__([^_]+)__/g, '$1$2')
    .replace(/`/g, '')
    .replace(/\s+/g, ' ')
    .trim()

  if (working.length <= maxLen) return working
  const slice = working.slice(0, maxLen)
  const lastSpace = slice.lastIndexOf(' ')
  return `${(lastSpace > maxLen * 0.5 ? slice.slice(0, lastSpace) : slice).replace(/[,;:-]+$/, '')}…`
}

const DEFAULT_CTX: SummaryContextValue = {
  mode: 'plain',
  setMode: () => {},
  toggleMode: () => {},
  workerBusy: false,
  summarizerStatus: null,
  getEntry: () => undefined,
  requestSummary: () => {},
  forceSummarize: () => {},
}

const SummaryContext = createContext<SummaryContextValue>(DEFAULT_CTX)

function mapResultToEntry(res: HumanSummaryResult): SummaryEntry {
  const status = res.status === 'missing' ? 'loading' : res.status
  return {
    status,
    summary: res.summary || res.fallback || '',
    bullets: res.bullets?.length ? res.bullets : res.fallback_bullets || [],
    fallback: res.fallback || '',
    fallbackBullets: res.fallback_bullets || [],
    model: res.model || '',
    cached: Boolean(res.cached),
    error: res.error,
  }
}

export function SummaryProvider({
  workerBusy,
  summarizerStatus,
  children,
}: {
  workerBusy: boolean
  summarizerStatus: SummarizerStatus | null
  children: ReactNode
}) {
  const [mode, setModeState] = useState<SummaryDisplayMode>(() => readInitialMode())
  const [entries, setEntries] = useState<Record<string, SummaryEntry>>({})
  const entriesRef = useRef<Record<string, SummaryEntry>>(entries)
  entriesRef.current = entries

  const lookupBatchRef = useRef<Map<string, PendingLookupJob>>(new Map())
  const lookupTimerRef = useRef<number | null>(null)
  const generateQueueRef = useRef<PendingGenerateJob[]>([])
  const queuedKeysRef = useRef<Set<string>>(new Set())
  const runningGenerateRef = useRef(false)
  const requestedKeysRef = useRef<Set<string>>(new Set())
  const deferredMetaRef = useRef<Map<string, { text: string; kind: SummaryKind; context: string }>>(
    new Map(),
  )
  const prevWorkerBusyRef = useRef(workerBusy)

  const setMode = useCallback((next: SummaryDisplayMode) => {
    setModeState(next)
    try {
      window.localStorage.setItem(STORAGE_KEY, next)
    } catch {
      // ignore
    }
  }, [])

  const toggleMode = useCallback(() => {
    setModeState((prev) => {
      const next: SummaryDisplayMode = prev === 'plain' ? 'raw' : 'plain'
      try {
        window.localStorage.setItem(STORAGE_KEY, next)
      } catch {
        // ignore
      }
      return next
    })
  }, [])

  const pumpGenerateQueue = useCallback(() => {
    if (runningGenerateRef.current) return
    const nextJob = generateQueueRef.current.shift()
    if (!nextJob) return

    runningGenerateRef.current = true
    queuedKeysRef.current.delete(nextJob.localKey)

    setEntries((prev) => {
      const existing = prev[nextJob.localKey]
      return {
        ...prev,
        [nextJob.localKey]: {
          status: 'loading',
          summary: existing?.summary || existing?.fallback || quickCleanPreview(nextJob.text),
          bullets: existing?.bullets || existing?.fallbackBullets || [],
          fallback: existing?.fallback || quickCleanPreview(nextJob.text),
          fallbackBullets: existing?.fallbackBullets || [],
          model: existing?.model || '',
          cached: false,
        },
      }
    })

    api
      .summarizeText({
        text: nextJob.text,
        kind: nextJob.kind,
        context: nextJob.context || undefined,
        force: nextJob.force,
        regenerate: nextJob.regenerate,
      })
      .then((res) => {
        const mapped = mapResultToEntry(res)
        if (mapped.status === 'deferred') {
          deferredMetaRef.current.set(nextJob.localKey, {
            text: nextJob.text,
            kind: nextJob.kind,
            context: nextJob.context,
          })
        } else {
          deferredMetaRef.current.delete(nextJob.localKey)
        }
        setEntries((prev) => ({
          ...prev,
          [nextJob.localKey]: mapped,
        }))
      })
      .catch((err: Error) => {
        setEntries((prev) => {
          const existing = prev[nextJob.localKey]
          return {
            ...prev,
            [nextJob.localKey]: {
              status: 'error',
              summary: existing?.fallback || quickCleanPreview(nextJob.text),
              bullets: existing?.fallbackBullets || [],
              fallback: existing?.fallback || quickCleanPreview(nextJob.text),
              fallbackBullets: existing?.fallbackBullets || [],
              model: '',
              cached: false,
              error: err.message,
            },
          }
        })
      })
      .finally(() => {
        runningGenerateRef.current = false
        pumpGenerateQueue()
      })
  }, [])

  const enqueueGenerate = useCallback(
    (job: PendingGenerateJob) => {
      if (queuedKeysRef.current.has(job.localKey) && !job.force && !job.regenerate) return
      queuedKeysRef.current.add(job.localKey)
      if (job.force || job.regenerate) {
        // Prioritize user-triggered requests at the front of the queue.
        generateQueueRef.current.unshift(job)
      } else {
        generateQueueRef.current.push(job)
      }
      pumpGenerateQueue()
    },
    [pumpGenerateQueue],
  )

  const flushLookupBatch = useCallback(() => {
    lookupTimerRef.current = null
    if (lookupBatchRef.current.size === 0) return

    const batch = Array.from(lookupBatchRef.current.values())
    lookupBatchRef.current.clear()

    api
      .lookupSummaries(
        batch.map((job) => ({
          text: job.text,
          kind: job.kind,
          context: job.context || undefined,
        })),
      )
      .then((res) => {
        // Match response entries back to batch items by index/order via server items map.
        const values = Object.values(res.items)
        // Server keys are SHA-256 of (version, kind, context, text). Map in request order when lengths match,
        // or fall back to direct summarize when deduplicated.
        const resultByFallbackKey = new Map<string, HumanSummaryResult>()
        for (const item of values) {
          resultByFallbackKey.set(item.cache_key, item)
        }

        // To align uniquely when batch has distinct texts, lookup returns keys in insertion order in Python 3.7+.
        const uniqueOrderedJobs: PendingLookupJob[] = []
        const seenContent = new Set<string>()
        for (const job of batch) {
          const sig = `${job.kind}\n${job.context.trim()}\n${job.text.trim()}`
          if (!seenContent.has(sig)) {
            seenContent.add(sig)
            uniqueOrderedJobs.push(job)
          }
        }

        const updates: Record<string, SummaryEntry> = {}
        const toGenerate: PendingGenerateJob[] = []

        if (uniqueOrderedJobs.length === values.length) {
          for (let i = 0; i < uniqueOrderedJobs.length; i++) {
            const job = uniqueOrderedJobs[i]
            const item = values[i]
            const mapped = mapResultToEntry(item)
            if (item.status === 'missing') {
              mapped.status = 'loading'
              toGenerate.push({
                localKey: job.localKey,
                text: job.text,
                kind: job.kind,
                context: job.context,
                force: false,
                regenerate: false,
              })
            } else if (item.status === 'deferred') {
              deferredMetaRef.current.set(job.localKey, {
                text: job.text,
                kind: job.kind,
                context: job.context,
              })
            }
            updates[job.localKey] = mapped
          }
        } else {
          // Safe fallback if server deduplicated differently
          for (const job of batch) {
            toGenerate.push({
              localKey: job.localKey,
              text: job.text,
              kind: job.kind,
              context: job.context,
              force: false,
              regenerate: false,
            })
          }
        }

        if (Object.keys(updates).length > 0) {
          setEntries((prev) => ({ ...prev, ...updates }))
        }
        for (const genJob of toGenerate) {
          enqueueGenerate(genJob)
        }
      })
      .catch(() => {
        // If lookup fails transiently, allow components to keep clean preview and retry later.
        for (const job of batch) {
          requestedKeysRef.current.delete(job.localKey)
        }
      })
  }, [enqueueGenerate])

  const requestSummary = useCallback(
    (localKey: string, text: string, kind: SummaryKind, context = '') => {
      if (!text.trim()) return
      if (requestedKeysRef.current.has(localKey)) return
      const existing = entriesRef.current[localKey]
      if (existing && (existing.status === 'ready' || existing.status === 'passthrough')) {
        return
      }
      requestedKeysRef.current.add(localKey)
      lookupBatchRef.current.set(localKey, { localKey, text, kind, context })
      if (lookupTimerRef.current === null) {
        lookupTimerRef.current = window.setTimeout(flushLookupBatch, 30)
      }
    },
    [flushLookupBatch],
  )

  const forceSummarize = useCallback(
    (
      localKey: string,
      text: string,
      kind: SummaryKind,
      context = '',
      regenerate = false,
    ) => {
      if (!text.trim()) return
      requestedKeysRef.current.add(localKey)
      deferredMetaRef.current.delete(localKey)
      enqueueGenerate({
        localKey,
        text,
        kind,
        context,
        force: true,
        regenerate,
      })
    },
    [enqueueGenerate],
  )

  // When a local build worker finishes (busy -> idle), automatically resume deferred summaries.
  useEffect(() => {
    const wasBusy = prevWorkerBusyRef.current
    prevWorkerBusyRef.current = workerBusy
    if (wasBusy && !workerBusy && deferredMetaRef.current.size > 0) {
      const pending = Array.from(deferredMetaRef.current.entries())
      deferredMetaRef.current.clear()
      for (const [localKey, meta] of pending) {
        enqueueGenerate({
          localKey,
          text: meta.text,
          kind: meta.kind,
          context: meta.context,
          force: false,
          regenerate: false,
        })
      }
    }
  }, [workerBusy, enqueueGenerate])

  useEffect(() => {
    return () => {
      if (lookupTimerRef.current !== null) {
        window.clearTimeout(lookupTimerRef.current)
      }
    }
  }, [])

  const getEntry = useCallback((localKey: string) => entries[localKey], [entries])

  const value = useMemo<SummaryContextValue>(
    () => ({
      mode,
      setMode,
      toggleMode,
      workerBusy,
      summarizerStatus,
      getEntry,
      requestSummary,
      forceSummarize,
    }),
    [mode, setMode, toggleMode, workerBusy, summarizerStatus, getEntry, requestSummary, forceSummarize],
  )

  return <SummaryContext.Provider value={value}>{children}</SummaryContext.Provider>
}

export function useSummaryContext(): SummaryContextValue {
  return useContext(SummaryContext)
}
