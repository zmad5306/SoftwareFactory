import { ArrowRight, Check, GitBranch, Loader2, Pause, RotateCcw, Sparkles, X } from 'lucide-react'
import { memo, useEffect, useState } from 'react'
import {
  PIPELINE_STAGES,
  buildIterationSummary,
  formatTokens,
  formatUsd,
  resolvePipelineStageStates,
  uncachedTokens,
} from '../format'
import type { ActiveRunState } from '../types'
import { CompactTpsMeter } from './ThroughputGauge'

interface ActiveRunParentStory {
  number: number
  title: string
  done?: number
  total?: number
}

interface ActiveRunStripProps {
  activeRun: ActiveRunState
  factoryPaused?: boolean
  parentStory?: ActiveRunParentStory | null
  onSelectIssue?: (issueNumber: number) => void
  onOpenMonitor: () => void
}

function secondsSince(iso?: string, nowMs = Date.now()): number {
  if (!iso) return 0
  const ts = Date.parse(iso)
  if (Number.isNaN(ts)) return 0
  return Math.max(0, Math.floor((nowMs - ts) / 1000))
}

export const ActiveRunStrip = memo(function ActiveRunStrip({
  activeRun,
  factoryPaused = false,
  parentStory,
  onSelectIssue,
  onOpenMonitor,
}: ActiveRunStripProps) {
  const [nowMs, setNowMs] = useState(() => Date.now())

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(id)
  }, [])

  const stageStates = resolvePipelineStageStates(activeRun)
  const activeUncached = uncachedTokens(activeRun.usage)
  const isRunPaused = Boolean(activeRun.paused)
  const isRunPausing = Boolean((factoryPaused || activeRun.pause_requested) && !isRunPaused)
  const actionSecs = secondsSince(
    isRunPaused ? activeRun.paused_at || activeRun.action_started_at : activeRun.action_started_at || activeRun.started_at,
    nowMs,
  )
  const stepLabel =
    activeRun.current_step && activeRun.max_steps
      ? `Step ${activeRun.current_step}/${activeRun.max_steps}`
      : null
  const buildSteps = activeRun.build_steps ?? []
  const activeBuildStep =
    activeRun.active_build_step ??
    (() => {
      const found =
        buildSteps.find((s) => s.status === 'active') ??
        buildSteps.find((s) => s.status === 'failed')
      if (!found) return null
      return {
        step_id: found.step_id,
        step_index: found.index,
        total_steps: found.total,
        title: found.title,
        status: found.status,
      }
    })()
  const isFallbackActive = activeRun.current_stage === 'fallback_unblock'
  const prov = activeRun.provenance
  const usedFrontier = Boolean(
    isFallbackActive ||
      activeRun.active_tier === 'frontier' ||
      (prov && (prov.frontier_calls > 0 || prov.used_fallback_unblock)),
  )

  const iterationSummary = buildIterationSummary(activeRun, {
    splitFrom: parentStory?.number ?? null,
  })

  return (
    <div
      className={`active-strip ${isFallbackActive ? 'is-fallback' : ''} ${
        isRunPaused ? 'is-paused' : ''
      }`}
      role="status"
      aria-live="polite"
    >
      <div className="active-strip-info">
        {isRunPaused ? (
          <Pause size={16} style={{ color: 'var(--amber)' }} />
        ) : (
          <Loader2 size={16} className="spin" />
        )}
        {isRunPaused && (
          <span
            className="badge badge-amber"
            title={activeRun.paused_detail || 'Paused cleanly at step boundary'}
          >
            Paused
          </span>
        )}
        {isRunPausing && (
          <span
            className="badge badge-amber"
            title="Factory pause requested — waiting for current turn/command to finish"
          >
            Pausing…
          </span>
        )}
        {parentStory && (
          <button
            type="button"
            className="badge badge-teal mono"
            style={{ cursor: onSelectIssue ? 'pointer' : 'default', border: 'none' }}
            title={`Parent story #${parentStory.number}: ${parentStory.title}${
              parentStory.total ? ` (${parentStory.done ?? 0}/${parentStory.total} done)` : ''
            }`}
            onClick={() => onSelectIssue?.(parentStory.number)}
          >
            <GitBranch size={11} />
            Parent #{parentStory.number}
          </button>
        )}
        <span className="badge badge-cobalt mono">#{activeRun.issue_number}</span>
        <span className="active-strip-title">{activeRun.issue_title}</span>
        <span
          className={`badge badge-${iterationSummary.tone}`}
          title={iterationSummary.sentence}
        >
          {iterationSummary.badge}
        </span>
        <span
          style={{
            fontSize: 12,
            color: 'var(--text-secondary)',
            maxWidth: 420,
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            whiteSpace: 'nowrap',
          }}
          title={iterationSummary.sentence}
        >
          {iterationSummary.sentence}
        </span>
        {isFallbackActive && (
          <span
            className="badge badge-amber"
            title={
              activeRun.fallback_reason ||
              'Frontier model stepped in to unblock a stalled local build'
            }
          >
            <Sparkles size={11} />
            Frontier assist
          </span>
        )}
        {activeBuildStep && buildSteps.length >= 2 && (
          <span
            className={`badge badge-${
              activeBuildStep.status === 'failed'
                ? 'crimson'
                : activeBuildStep.status === 'completed'
                  ? 'emerald'
                  : 'teal'
            } mono`}
            title={buildSteps
              .map(
                (s) =>
                  `${s.status === 'completed' ? '✓' : s.status === 'active' ? '▶' : s.status === 'failed' ? '✗' : '○'} Step ${s.index}/${s.total}: ${s.title}`,
              )
              .join('\n')}
          >
            {activeBuildStep.status === 'completed'
              ? '✓'
              : activeBuildStep.status === 'failed'
                ? '✗'
                : '▶'}{' '}
            Step {activeBuildStep.step_index}/{activeBuildStep.total_steps}: {activeBuildStep.title}
          </span>
        )}
        {stepLabel && <span className="badge badge-slate mono">{stepLabel}</span>}
        {activeRun.current_action && (
          <span
            className="mono"
            style={{
              fontSize: 12,
              color: 'var(--text-secondary)',
              maxWidth: 340,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
            title={activeRun.current_action}
          >
            {activeRun.current_action} ({actionSecs}s)
          </span>
        )}
        {activeRun.rework_cycles > 0 && (
          <span className="badge badge-amber mono">
            <RotateCcw size={11} />
            {activeRun.max_rework_cycles > 0
              ? `Cycle ${activeRun.rework_cycles}/${activeRun.max_rework_cycles}`
              : `Cycle ${activeRun.rework_cycles}`}
          </span>
        )}
      </div>

      <div className="active-strip-stages">
        {PIPELINE_STAGES.map((stage) => {
          const resolved = stageStates[stage.key]
          const status = resolved?.status ?? 'pending'
          const isBuildFallback = stage.key === 'build' && isFallbackActive
          const cls = isBuildFallback
            ? 'fallback'
            : status === 'active'
              ? 'active'
              : status === 'failed'
                ? 'failed'
                : status === 'done'
                  ? 'done'
                  : status === 'prior'
                    ? 'prior'
                    : status === 'skipped'
                      ? 'skipped'
                      : ''
          const title = isBuildFallback
            ? 'Build — Frontier fallback unblock active'
            : status === 'failed'
              ? `${stage.label}: ${resolved.lastDecision ?? 'failed'} (triggered rework)`
              : status === 'stale'
                ? `${stage.label}: needs re-run after rework`
                : status === 'prior'
                  ? `${stage.label}: prior run${resolved.skippedReason ? ` (${resolved.skippedReason})` : ''}`
                  : status === 'skipped'
                    ? `${stage.label}: skipped${resolved.skippedReason ? ` (${resolved.skippedReason})` : ''}`
                    : stage.label
          return (
            <span key={stage.key} className={`mini-stage ${cls}`} title={title}>
              {status === 'done' && !isBuildFallback && <Check size={11} />}
              {status === 'failed' && !isBuildFallback && <X size={11} />}
              {isBuildFallback ? 'Assist' : stage.short}
            </span>
          )
        })}
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
        <CompactTpsMeter throughput={activeRun.throughput} />
        {prov && (usedFrontier || prov.local_calls > 0) && (
          <span
            className={`badge badge-${usedFrontier ? 'amber' : 'emerald'} mono`}
            title={`Local: ${prov.local_calls} calls (${formatTokens(prov.local_uncached_tokens)} uncached) · Frontier: ${prov.frontier_calls} calls (${formatTokens(prov.frontier_uncached_tokens)} uncached)`}
          >
            {usedFrontier
              ? `L:${formatTokens(prov.local_uncached_tokens)} / F:${formatTokens(prov.frontier_uncached_tokens)}`
              : 'Local'}
          </span>
        )}
        <span className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
          {formatTokens(activeUncached)} tok · {formatUsd(activeRun.usage?.estimated_cost_usd ?? 0)}
        </span>
        <button
          id="btn-open-live-monitor"
          type="button"
          className="btn btn-sm"
          onClick={onOpenMonitor}
        >
          <span>Monitor</span>
          <ArrowRight size={13} />
        </button>
      </div>
    </div>
  )
})
