import { ArrowRight, Check, Loader2, RotateCcw, X } from 'lucide-react'
import { useEffect, useState } from 'react'
import {
  PIPELINE_STAGES,
  formatTokens,
  formatUsd,
  resolvePipelineStageStates,
} from '../format'
import type { ActiveRunState } from '../types'

interface ActiveRunStripProps {
  activeRun: ActiveRunState
  onOpenMonitor: () => void
}

function secondsSince(iso?: string, nowMs = Date.now()): number {
  if (!iso) return 0
  const ts = Date.parse(iso)
  if (Number.isNaN(ts)) return 0
  return Math.max(0, Math.floor((nowMs - ts) / 1000))
}

export function ActiveRunStrip({ activeRun, onOpenMonitor }: ActiveRunStripProps) {
  const [nowMs, setNowMs] = useState(() => Date.now())

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(id)
  }, [])

  const stageStates = resolvePipelineStageStates(activeRun)
  const totalTokens =
    (activeRun.usage?.prompt_tokens ?? 0) + (activeRun.usage?.completion_tokens ?? 0)
  const actionSecs = secondsSince(activeRun.action_started_at || activeRun.started_at, nowMs)
  const stepLabel =
    activeRun.current_step && activeRun.max_steps
      ? `Step ${activeRun.current_step}/${activeRun.max_steps}`
      : null

  return (
    <div className="active-strip" role="status" aria-live="polite">
      <div className="active-strip-info">
        <Loader2 size={16} className="spin" />
        <span className="badge badge-cobalt mono">#{activeRun.issue_number}</span>
        <span className="active-strip-title">{activeRun.issue_title}</span>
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
          const cls =
            status === 'active'
              ? 'active'
              : status === 'failed'
                ? 'failed'
                : status === 'done'
                  ? 'done'
                  : ''
          const title =
            status === 'failed'
              ? `${stage.label}: ${resolved.lastDecision ?? 'failed'} (rework triggered)`
              : status === 'stale'
                ? `${stage.label}: awaiting re-verification after rework`
                : stage.label
          return (
            <span key={stage.key} className={`mini-stage ${cls}`} title={title}>
              {status === 'done' && <Check size={11} />}
              {status === 'failed' && <X size={11} />}
              {stage.short}
            </span>
          )
        })}
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
        <span className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
          {formatTokens(totalTokens)} tok · {formatUsd(activeRun.usage?.estimated_cost_usd ?? 0)}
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
}
