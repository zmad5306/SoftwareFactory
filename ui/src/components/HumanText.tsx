import { ChevronDown, ChevronRight, RefreshCw, Sparkles } from 'lucide-react'
import { useEffect, useMemo, useState, type MouseEvent, type ReactNode } from 'react'
import {
  makeSummaryLocalKey,
  quickCleanPreview,
  useSummaryContext,
} from '../summaryStore'
import type { SummaryKind } from '../types'

export interface HumanTextProps {
  text: string | null | undefined
  kind: SummaryKind
  context?: string
  variant?: 'block' | 'compact' | 'inline'
  className?: string
  rawLabel?: string
  rawRenderer?: () => ReactNode
  stopPropagation?: boolean
}

export function HumanText({
  text,
  kind,
  context = '',
  variant = 'block',
  className = '',
  rawLabel = 'Show raw',
  rawRenderer,
  stopPropagation = false,
}: HumanTextProps) {
  const { mode, getEntry, requestSummary, forceSummarize } = useSummaryContext()
  const rawText = (text ?? '').trim()

  const localKey = useMemo(
    () => (rawText ? makeSummaryLocalKey(rawText, kind, context) : ''),
    [rawText, kind, context],
  )
  const entry = localKey ? getEntry(localKey) : undefined

  // Local per-instance override scoped to current localKey: null = follow global Plain/Raw mode.
  const [localOverride, setLocalOverride] = useState<{ key: string; showRaw: boolean } | null>(null)
  const localShowRaw = localOverride && localOverride.key === localKey ? localOverride.showRaw : null

  const showingRaw = localShowRaw !== null ? localShowRaw : mode === 'raw'

  // Only request a local-model summary when we're actually displaying Plain English.
  useEffect(() => {
    if (!rawText || showingRaw) return
    requestSummary(localKey, rawText, kind, context)
  }, [localKey, rawText, kind, context, showingRaw, requestSummary])

  const previewFallback = useMemo(
    () => (rawText ? quickCleanPreview(rawText, variant === 'compact' ? 170 : 240) : ''),
    [rawText, variant],
  )

  if (!rawText) return null

  const handleStop = (e: MouseEvent) => {
    if (stopPropagation) {
      e.stopPropagation()
    }
  }

  const handleToggleRaw = (e: MouseEvent) => {
    if (stopPropagation) e.stopPropagation()
    setLocalOverride((prev) => {
      const current = prev && prev.key === localKey ? prev.showRaw : mode === 'raw'
      return { key: localKey, showRaw: !current }
    })
  }

  const handleForceSummarize = (e: MouseEvent, regenerate = false) => {
    if (stopPropagation) e.stopPropagation()
    setLocalOverride({ key: localKey, showRaw: false })
    forceSummarize(localKey, rawText, kind, context, regenerate)
  }

  const displaySummary = entry?.summary || entry?.fallback || previewFallback
  const displayBullets = entry?.bullets ?? entry?.fallbackBullets ?? []
  const status = entry?.status ?? 'loading'
  const isLoading = !showingRaw && status === 'loading'
  const isDeferred = !showingRaw && status === 'deferred'
  const isError = !showingRaw && status === 'error'
  const isReady = !showingRaw && status === 'ready'
  const isPassthrough = status === 'passthrough'

  const hasMeaningfulRaw =
    Boolean(rawRenderer) ||
    !isPassthrough ||
    rawText.length > displaySummary.length + 12 ||
    rawText.includes('\n') ||
    rawText.includes('<!--') ||
    rawText.includes('```')

  const renderRawContent = () => {
    if (rawRenderer) return rawRenderer()
    return <pre className="human-raw-pre">{rawText}</pre>
  }

  if (variant === 'inline') {
    if (showingRaw) {
      return (
        <span className={`human-text-inline ${className}`} onClick={handleStop}>
          <span>{rawText}</span>
          {hasMeaningfulRaw && (
            <button
              type="button"
              className="human-inline-btn"
              onClick={handleToggleRaw}
              title="Switch back to plain-English summary"
            >
              Plain
            </button>
          )}
        </span>
      )
    }

    return (
      <span className={`human-text-inline ${className}`} onClick={handleStop}>
        <span>{displaySummary}</span>
        {isLoading && <span className="human-inline-dot" title="Simplifying with local model…" />}
        {isDeferred && (
          <button
            type="button"
            className="human-inline-btn"
            onClick={(e) => handleForceSummarize(e, false)}
            title="Build is running — click to summarize now anyway"
          >
            Summarize
          </button>
        )}
        {hasMeaningfulRaw && (
          <button
            type="button"
            className="human-inline-btn"
            onClick={handleToggleRaw}
            title="Show raw original text"
          >
            raw
          </button>
        )}
      </span>
    )
  }

  if (variant === 'compact') {
    return (
      <div className={`human-text human-text-compact ${className}`} onClick={handleStop}>
        {showingRaw ? (
          <div className="human-raw-wrap">
            {renderRawContent()}
            <div className="human-meta-bar">
              <button
                type="button"
                className="human-meta-btn"
                onClick={handleToggleRaw}
              >
                <ChevronDown size={11} />
                <span>Plain English</span>
              </button>
            </div>
          </div>
        ) : (
          <>
            <div className="human-summary-copy">{displaySummary}</div>
            {displayBullets.length > 0 && (
              <ul className="human-summary-bullets">
                {displayBullets.slice(0, 3).map((b, i) => (
                  <li key={i}>{b}</li>
                ))}
              </ul>
            )}
            {(hasMeaningfulRaw || isLoading || isDeferred || isError) && (
              <div className="human-meta-bar">
                {isLoading && (
                  <span className="human-meta-status">
                    <span className="human-inline-dot" />
                    <span>Simplifying…</span>
                  </span>
                )}
                {isDeferred && (
                  <>
                    <span className="human-meta-status" title="Paused while a local build is running">
                      Paused while building
                    </span>
                    <button
                      type="button"
                      className="human-meta-btn accent"
                      onClick={(e) => handleForceSummarize(e, false)}
                    >
                      <Sparkles size={10} />
                      <span>Summarize</span>
                    </button>
                  </>
                )}
                {isError && (
                  <button
                    type="button"
                    className="human-meta-btn"
                    onClick={(e) => handleForceSummarize(e, false)}
                    title={entry?.error || 'Local model unavailable — retry summary'}
                  >
                    <RefreshCw size={10} />
                    <span>Retry summary</span>
                  </button>
                )}
                {hasMeaningfulRaw && (
                  <button
                    type="button"
                    className="human-meta-btn"
                    onClick={handleToggleRaw}
                  >
                    <ChevronRight size={11} />
                    <span>{rawLabel}</span>
                  </button>
                )}
              </div>
            )}
          </>
        )}
      </div>
    )
  }

  // Default: 'block' variant
  return (
    <div className={`human-text human-text-block ${className}`} onClick={handleStop}>
      {showingRaw ? (
        <div className="human-raw-wrap">
          <div className="human-meta-bar human-meta-bar-top">
            <span className="human-meta-status">Original raw output</span>
            <button
              type="button"
              className="human-meta-btn"
              onClick={handleToggleRaw}
            >
              <ChevronDown size={12} />
              <span>Show plain English</span>
            </button>
          </div>
          {renderRawContent()}
        </div>
      ) : (
        <>
          <div className="human-summary-copy">{displaySummary}</div>
          {displayBullets.length > 0 && (
            <ul className="human-summary-bullets">
              {displayBullets.map((b, i) => (
                <li key={i}>{b}</li>
              ))}
            </ul>
          )}
          {(hasMeaningfulRaw || isLoading || isDeferred || isError || isReady) && (
            <div className="human-meta-bar">
              {isLoading && (
                <span className="human-meta-status">
                  <span className="human-inline-dot" />
                  <span>Simplifying with local model…</span>
                </span>
              )}
              {isDeferred && (
                <>
                  <span
                    className="human-meta-status"
                    title="Auto-summary paused while a build is running to keep your GPU free"
                  >
                    Paused during build
                  </span>
                  <button
                    type="button"
                    className="human-meta-btn accent"
                    onClick={(e) => handleForceSummarize(e, false)}
                  >
                    <Sparkles size={11} />
                    <span>Summarize now</span>
                  </button>
                </>
              )}
              {isError && (
                <button
                  type="button"
                  className="human-meta-btn"
                  onClick={(e) => handleForceSummarize(e, false)}
                  title={entry?.error || 'Local model unavailable — showing cleaned preview'}
                >
                  <RefreshCw size={11} />
                  <span>Retry local summary</span>
                </button>
              )}
              {isReady && (
                <button
                  type="button"
                  className="human-meta-btn subtle"
                  onClick={(e) => handleForceSummarize(e, true)}
                  title={`Regenerate plain-English summary${entry?.model ? ` (${entry.model})` : ''}`}
                >
                  <RefreshCw size={10} />
                  <span>Refresh</span>
                </button>
              )}
              {hasMeaningfulRaw && (
                <button
                  type="button"
                  className="human-meta-btn"
                  onClick={handleToggleRaw}
                >
                  <ChevronRight size={12} />
                  <span>{rawLabel}</span>
                </button>
              )}
            </div>
          )}
        </>
      )}
    </div>
  )
}
