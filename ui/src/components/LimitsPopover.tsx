import { ChevronDown, SlidersHorizontal } from 'lucide-react'
import { memo, useEffect, useRef, useState } from 'react'
import { formatTokens } from '../format'
import type { OverviewPayload } from '../types'

interface LimitsPopoverProps {
  guardrails: OverviewPayload['guardrails']
}

function formatTimeout(seconds: number): string {
  if (seconds >= 60 && seconds % 60 === 0) {
    return `${seconds / 60}m`
  }
  return `${seconds}s`
}

export const LimitsPopover = memo(function LimitsPopover({ guardrails }: LimitsPopoverProps) {
  const [open, setOpen] = useState(false)
  const wrapRef = useRef<HTMLDivElement | null>(null)
  const btnRef = useRef<HTMLButtonElement | null>(null)

  useEffect(() => {
    if (!open) return

    const onPointerDown = (e: PointerEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setOpen(false)
      }
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        setOpen(false)
        btnRef.current?.focus()
      }
    }

    document.addEventListener('pointerdown', onPointerDown)
    window.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [open])

  const retryLabel = guardrails.max_rework_cycles > 0 ? 'Rework cycles' : 'Stalled retries'
  const retryValue =
    guardrails.max_rework_cycles > 0
      ? `${guardrails.max_rework_cycles}`
      : `max ${guardrails.max_stagnant_cycles ?? 3}`

  const wallMinutes =
    (guardrails.max_wall_time_seconds ?? 0) > 0
      ? Math.round((guardrails.max_wall_time_seconds ?? 0) / 60)
      : null

  const summaryParts = [
    guardrails.max_rework_cycles > 0
      ? `${guardrails.max_rework_cycles} rework`
      : `max ${guardrails.max_stagnant_cycles ?? 3} stalled retries`,
    wallMinutes != null ? `${wallMinutes}m` : null,
    `${formatTokens(guardrails.max_tokens_per_issue)} tok`,
    `$${guardrails.max_cost_usd_per_issue.toFixed(2)}`,
  ].filter(Boolean)

  const rows: Array<{ label: string; value: string }> = [
    { label: retryLabel, value: retryValue },
    ...(wallMinutes != null ? [{ label: 'Wall time', value: `${wallMinutes}m` }] : []),
    { label: 'Token budget', value: `${formatTokens(guardrails.max_tokens_per_issue)} tok` },
    { label: 'Cost cap', value: `$${guardrails.max_cost_usd_per_issue.toFixed(2)}` },
    ...((guardrails.max_consecutive_same_local_failures ?? 0) > 0
      ? [
          {
            label: 'Same-error cap',
            value: `${guardrails.max_consecutive_same_local_failures}`,
          },
        ]
      : []),
    ...(guardrails.command_timeout_seconds > 0
      ? [
          {
            label: 'Command timeout',
            value: formatTimeout(guardrails.command_timeout_seconds),
          },
        ]
      : []),
  ]

  return (
    <div className="subnav-limits-wrap" ref={wrapRef}>
      <button
        ref={btnRef}
        id="btn-subnav-limits"
        type="button"
        className={`subnav-limits-btn ${open ? 'open' : ''}`}
        aria-label="Run limits"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls="subnav-limits-popover"
        onClick={() => setOpen((prev) => !prev)}
        title={`Limits: ${summaryParts.join(' · ')}`}
      >
        <SlidersHorizontal size={12} aria-hidden="true" />
        <span className="subnav-limits-label">Limits</span>
        <ChevronDown
          size={12}
          className={`profile-chevron ${open ? 'open' : ''}`}
          aria-hidden="true"
        />
      </button>

      {open && (
        <div
          id="subnav-limits-popover"
          className="subnav-limits-popover"
          role="dialog"
          aria-label="Run guardrails and limits"
        >
          <div className="profile-menu-header">
            <span>Run limits</span>
            <span className="profile-menu-count">Per issue</span>
          </div>

          <dl className="limits-popover-list">
            {rows.map((row) => (
              <div key={row.label} className="limits-popover-row">
                <dt className="limits-popover-label">{row.label}</dt>
                <dd className="limits-popover-value mono">{row.value}</dd>
              </div>
            ))}
          </dl>

          <div className="profile-menu-footer">
            Configured under <code>guardrails:</code> in <code>vibefab.yml</code>.
          </div>
        </div>
      )}
    </div>
  )
})
