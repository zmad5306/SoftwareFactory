import { Gauge } from 'lucide-react'
import { formatTokens, formatTps } from '../format'
import type { LiveThroughputState, ThroughputStats } from '../types'

interface ThroughputGaugeProps {
  live?: LiveThroughputState | null
  completed?: ThroughputStats | null
  isActive: boolean
  issueNumber?: number | null
  modelName?: string
  compact?: boolean
  cluster?: boolean
}

const SCALE_STEPS = [40, 60, 100, 150, 200, 300, 500, 1000]
const START_DEG = -195
const END_DEG = 15
const SWEEP_DEG = END_DEG - START_DEG // 210 deg
const CX = 92
const CY = 92
const RADIUS = 64
const ARC_LENGTH = 2 * Math.PI * RADIUS * (SWEEP_DEG / 360)

function pickScaleCeiling(peakValue: number): number {
  const target = Math.max(40, peakValue * 1.18)
  for (const step of SCALE_STEPS) {
    if (step >= target) return step
  }
  return Math.ceil(target / 250) * 250
}

function polarToCartesian(cx: number, cy: number, r: number, angleDeg: number): [number, number] {
  const rad = (angleDeg * Math.PI) / 180
  return [cx + r * Math.cos(rad), cy + r * Math.sin(rad)]
}

const [START_ARC_X] = polarToCartesian(CX, CY, RADIUS, START_DEG)
const [END_ARC_X, END_ARC_Y] = polarToCartesian(CX, CY, RADIUS, END_DEG)
const TOP_LABEL_Y = CY - RADIUS - 18
const END_LABEL_Y = Math.round(END_ARC_Y) + 18

function describeArc(cx: number, cy: number, r: number, startDeg: number, endDeg: number): string {
  const [sx, sy] = polarToCartesian(cx, cy, r, startDeg)
  const [ex, ey] = polarToCartesian(cx, cy, r, endDeg)
  const largeArc = endDeg - startDeg > 180 ? 1 : 0
  return `M ${sx.toFixed(2)} ${sy.toFixed(2)} A ${r} ${r} 0 ${largeArc} 1 ${ex.toFixed(2)} ${ey.toFixed(2)}`
}

function angleForValue(value: number, scaleMax: number): number {
  const frac = Math.max(0, Math.min(1, value / Math.max(1, scaleMax)))
  return START_DEG + frac * SWEEP_DEG
}

export function ThroughputGauge({
  live,
  completed,
  isActive,
  issueNumber,
  modelName,
  compact = false,
  cluster = false,
}: ThroughputGaugeProps) {
  const streamingState = isActive ? live?.streaming_state ?? 'idle' : 'idle'
  const currentTps = isActive ? live?.current_tps ?? 0 : 0
  const lastTps = isActive ? live?.last_tps ?? 0 : 0
  const avgTps = isActive ? live?.avg_tps ?? 0 : completed?.avg_tokens_per_second ?? 0
  const maxTps = isActive ? live?.max_tps ?? 0 : completed?.max_tokens_per_second ?? 0
  const genSeconds = isActive
    ? live?.generation_seconds ?? 0
    : completed?.generation_seconds ?? 0
  const timedTokens = isActive
    ? live?.timed_completion_tokens ?? 0
    : completed?.timed_completion_tokens ?? 0
  const samples = isActive ? live?.samples ?? 0 : completed?.samples ?? 0
  const recentPoints = isActive ? live?.recent_points ?? [] : []

  // When actively working, dial shows live tok/s (or last step rate briefly).
  // When idle on a completed run, dial rests at the run's average tok/s so the gauge stays informative.
  const dialValue = isActive ? currentTps : avgTps
  // Guard dial scale against legacy burst-artifact peak outliers (e.g. 96k tok/s from buffered tool calls)
  // so the real live/average needle is never squashed to 0%.
  const safePeakForScale =
    avgTps > 0 && maxTps > Math.max(avgTps * 8, 2500) ? 0 : maxTps
  const scaleMax = pickScaleCeiling(Math.max(currentTps, safePeakForScale, avgTps, lastTps))
  const dialFrac = Math.max(0, Math.min(1, dialValue / Math.max(1, scaleMax)))
  const dashOffset = ARC_LENGTH * (1 - dialFrac)

  const trackPath = describeArc(CX, CY, RADIUS, START_DEG, END_DEG)
  const dialAngle = angleForValue(dialValue, scaleMax)
  const [dotX, dotY] = polarToCartesian(CX, CY, RADIUS, dialAngle)

  const hasPeakMarker = safePeakForScale > 0
  const peakAngle = angleForValue(safePeakForScale, scaleMax)
  const [peakInX, peakInY] = polarToCartesian(CX, CY, RADIUS - 8, peakAngle)
  const [peakOutX, peakOutY] = polarToCartesian(CX, CY, RADIUS + 8, peakAngle)

  const hasAvgMarker = avgTps > 0 && isActive
  const avgAngle = angleForValue(avgTps, scaleMax)
  const [avgInX, avgInY] = polarToCartesian(CX, CY, RADIUS - 7, avgAngle)
  const [avgOutX, avgOutY] = polarToCartesian(CX, CY, RADIUS + 5, avgAngle)

  const ticks = [0, 0.25, 0.5, 0.75, 1].map((frac) => {
    const deg = START_DEG + frac * SWEEP_DEG
    const [x1, y1] = polarToCartesian(CX, CY, RADIUS + 9, deg)
    const [x2, y2] = polarToCartesian(CX, CY, RADIUS + 13, deg)
    return { frac, x1, y1, x2, y2 }
  })

  const stateBadge = !isActive
    ? avgTps > 0 || maxTps > 0
      ? { label: 'Last run', tone: 'slate' }
      : { label: 'Standby', tone: 'slate' }
    : streamingState === 'generating'
      ? { label: 'Generating', tone: 'emerald' }
      : streamingState === 'prefill'
        ? { label: 'Prompting…', tone: 'amber' }
        : { label: 'Tools / checks', tone: 'slate' }

  const strokeColor =
    streamingState === 'generating'
      ? 'url(#tps-arc-grad)'
      : streamingState === 'prefill'
        ? 'var(--tone-amber-fg)'
        : isActive
          ? 'var(--tone-cobalt-fg)'
          : 'var(--tone-teal-fg)'

  // Build mini sparkline path when we have 2+ live samples
  let sparklinePath = ''
  let sparkAvgY: number | null = null
  if (recentPoints.length >= 2) {
    const sparkW = 196
    const sparkH = 26
    const sparkMax = Math.max(scaleMax * 0.85, ...recentPoints, safePeakForScale, 10)
    const stepX = sparkW / Math.max(1, recentPoints.length - 1)
    sparklinePath = recentPoints
      .map((pt, i) => {
        const x = i * stepX
        const y = sparkH - Math.max(2, Math.min(sparkH - 2, (pt / sparkMax) * (sparkH - 4) + 2))
        return `${i === 0 ? 'M' : 'L'} ${x.toFixed(1)} ${y.toFixed(1)}`
      })
      .join(' ')
    if (avgTps > 0) {
      sparkAvgY =
        sparkH - Math.max(2, Math.min(sparkH - 2, (avgTps / sparkMax) * (sparkH - 4) + 2))
    }
  }

  const dialSvg = (
    <div className="tps-gauge-dial-wrap">
      <svg
        className="tps-gauge-svg"
        viewBox="0 0 184 132"
        role="img"
        aria-label={`Throughput ${formatTps(dialValue)} tokens per second; average ${formatTps(avgTps)}, max ${formatTps(maxTps)}`}
      >
        <defs>
          <linearGradient id="tps-arc-grad" x1="0%" y1="100%" x2="100%" y2="0%">
            <stop offset="0%" stopColor="var(--tone-cobalt-fg)" />
            <stop offset="55%" stopColor="var(--tone-teal-fg)" />
            <stop offset="100%" stopColor="var(--tone-emerald-fg)" />
          </linearGradient>
        </defs>

        {/* Outer radial ticks */}
        {ticks.map((t) => (
          <line
            key={t.frac}
            x1={t.x1}
            y1={t.y1}
            x2={t.x2}
            y2={t.y2}
            className="tps-gauge-tick"
          />
        ))}

        {/* Background track */}
        <path d={trackPath} className="tps-gauge-track" />

        {/* Active fill arc */}
        <path
          d={trackPath}
          className="tps-gauge-fill"
          stroke={strokeColor}
          strokeDasharray={ARC_LENGTH}
          strokeDashoffset={dashOffset}
        />

        {/* Issue Avg reference tick */}
        {hasAvgMarker && (
          <line
            x1={avgInX}
            y1={avgInY}
            x2={avgOutX}
            y2={avgOutY}
            className="tps-gauge-avg-marker"
          >
            <title>Issue average: {formatTps(avgTps)} tok/s</title>
          </line>
        )}

        {/* Issue Max (Peak) reference tick */}
        {hasPeakMarker && (
          <line
            x1={peakInX}
            y1={peakInY}
            x2={peakOutX}
            y2={peakOutY}
            className="tps-gauge-peak-marker"
          >
            <title>Issue peak: {formatTps(maxTps)} tok/s</title>
          </line>
        )}

        {/* Active position indicator dot */}
        {dialValue > 0 && (
          <circle
            cx={dotX}
            cy={dotY}
            r={5}
            className={`tps-gauge-dot ${streamingState === 'generating' ? 'is-live' : ''}`}
          />
        )}

        {/* Scale labels */}
        <text
          x={START_ARC_X}
          y={END_LABEL_Y}
          className="tps-gauge-scale-label"
          textAnchor="middle"
        >
          0
        </text>
        <text
          x={CX}
          y={TOP_LABEL_Y}
          className="tps-gauge-scale-label"
          textAnchor="middle"
        >
          {Math.round(scaleMax / 2)}
        </text>
        <text
          x={END_ARC_X}
          y={END_LABEL_Y}
          className="tps-gauge-scale-label"
          textAnchor="middle"
        >
          {scaleMax}
        </text>

        {/* Center readout */}
        <text x={CX} y={CY - 8} className="tps-gauge-value" textAnchor="middle">
          {formatTps(dialValue)}
        </text>
        <text x={CX} y={CY + 8} className="tps-gauge-unit" textAnchor="middle">
          {isActive ? 'tok/s live' : 'tok/s avg'}
        </text>
      </svg>
    </div>
  )

  const statGrid = (
    <div className="tps-stat-grid">
      <div className="tps-stat-cell">
        <span className="tps-stat-label">
          {isActive && streamingState === 'generating'
            ? 'Live'
            : isActive && lastTps > 0
              ? 'Last'
              : 'Now'}
        </span>
        <span className="tps-stat-value mono">
          {formatTps(isActive ? (currentTps > 0 ? currentTps : lastTps) : 0)}
          <span className="tps-stat-unit">t/s</span>
        </span>
      </div>

      <div className="tps-stat-cell">
        <span className="tps-stat-label">
          <i className="tps-legend-dot avg" />
          Avg
        </span>
        <span className="tps-stat-value mono">
          {formatTps(avgTps)}
          <span className="tps-stat-unit">t/s</span>
        </span>
      </div>

      <div className="tps-stat-cell">
        <span className="tps-stat-label">
          <i className="tps-legend-dot peak" />
          Peak
        </span>
        <span className="tps-stat-value mono">
          {formatTps(maxTps)}
          <span className="tps-stat-unit">t/s</span>
        </span>
      </div>
    </div>
  )

  if (cluster) {
    return (
      <div
        className={`cockpit-bay cockpit-bay-tach ${streamingState === 'generating' ? 'is-generating' : ''}`}
        id="live-throughput-gauge"
        aria-label="Tokens per second tachometer"
      >
        <div className="cockpit-bay-head">
          <span className="cockpit-bay-kicker">
            <Gauge size={12} color="var(--tone-emerald-fg)" />
            <span>Inference Speed</span>
          </span>
          <span className={`badge badge-${stateBadge.tone}`}>
            {streamingState === 'generating' && <span className="tps-live-dot" />}
            {stateBadge.label}
          </span>
        </div>

        <div className="tps-cluster-body">
          {dialSvg}
          <div className="tps-gauge-details">
            {statGrid}
            <div className="tps-gauge-footer">
              {sparklinePath ? (
                <div className="tps-sparkline-wrap" title="Recent tokens/sec samples">
                  <svg viewBox="0 0 196 26" className="tps-sparkline-svg" aria-hidden="true">
                    {sparkAvgY !== null && (
                      <line
                        x1="0"
                        y1={sparkAvgY}
                        x2="196"
                        y2={sparkAvgY}
                        className="tps-sparkline-avg-line"
                      />
                    )}
                    <path d={sparklinePath} className="tps-sparkline-path" />
                  </svg>
                </div>
              ) : (
                <span className="mono tps-meta-text" title={modelName || undefined}>
                  {modelName ||
                    (samples > 0
                      ? `${samples} timed step${samples === 1 ? '' : 's'}`
                      : 'Standby…')}
                </span>
              )}
              <span className="mono tps-meta-text">
                {timedTokens > 0
                  ? `${formatTokens(timedTokens)} · ${genSeconds.toFixed(1)}s`
                  : samples > 0
                    ? `${samples} steps`
                    : '0.0s'}
              </span>
            </div>
          </div>
        </div>
      </div>
    )
  }

  return (
    <div
      className={`tps-gauge-card ${streamingState === 'generating' ? 'is-generating' : ''} ${
        compact ? 'is-compact' : ''
      }`}
      id="live-throughput-gauge"
      aria-label="Tokens per second gauge"
    >
      {dialSvg}

      <div className="tps-gauge-details">
        <div className="tps-gauge-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
            <Gauge size={14} color="var(--tone-emerald-fg)" />
            <strong style={{ fontSize: 13 }}>Inference speed</strong>
            {!compact && issueNumber != null && (
              <span className="badge badge-slate mono">Issue #{issueNumber}</span>
            )}
          </div>
          <span className={`badge badge-${stateBadge.tone}`}>
            {streamingState === 'generating' && <span className="tps-live-dot" />}
            {stateBadge.label}
          </span>
        </div>

        {statGrid}

        <div className="tps-gauge-footer">
          {sparklinePath ? (
            <div className="tps-sparkline-wrap" title="Recent tokens/sec samples">
              <svg viewBox="0 0 196 26" className="tps-sparkline-svg" aria-hidden="true">
                {sparkAvgY !== null && (
                  <line
                    x1="0"
                    y1={sparkAvgY}
                    x2="196"
                    y2={sparkAvgY}
                    className="tps-sparkline-avg-line"
                  />
                )}
                <path d={sparklinePath} className="tps-sparkline-path" />
              </svg>
            </div>
          ) : (
            <span className="mono tps-meta-text">
              {modelName || (samples > 0 ? `${samples} timed step${samples === 1 ? '' : 's'}` : 'Waiting for first tokens…')}
            </span>
          )}
          <span className="mono tps-meta-text">
            {timedTokens > 0
              ? `${formatTokens(timedTokens)} out · ${genSeconds.toFixed(1)}s`
              : samples > 0
                ? `${samples} steps`
                : '0.0s decode'}
          </span>
        </div>
      </div>
    </div>
  )
}

interface CompactTpsMeterProps {
  throughput?: LiveThroughputState | null
}

export function CompactTpsMeter({ throughput }: CompactTpsMeterProps) {
  if (!throughput) return null
  const isGenerating = throughput.streaming_state === 'generating'
  const isPrefill = throughput.streaming_state === 'prefill'
  const live = throughput.current_tps
  const avg = throughput.avg_tps
  const max = throughput.max_tps
  const display = isGenerating ? live : live > 0 ? live : avg
  const scaleMax = pickScaleCeiling(Math.max(live, max, avg, 40))
  const fillPct = Math.max(
    isGenerating && display > 0 ? 8 : 0,
    Math.min(100, Math.round((display / Math.max(1, scaleMax)) * 100)),
  )

  const tooltip = `Throughput — Live: ${formatTps(live)} tok/s · Issue avg: ${formatTps(avg)} tok/s · Issue max: ${formatTps(max)} tok/s`

  return (
    <span
      className={`compact-tps-pill mono ${isGenerating ? 'is-generating' : isPrefill ? 'is-prefill' : ''}`}
      id="active-strip-tps-meter"
      title={tooltip}
    >
      <Gauge size={12} />
      <span className="compact-tps-value">
        {isPrefill && display <= 0
          ? 'Prompting…'
          : `${formatTps(display)} tok/s`}
      </span>
      <span className="compact-tps-bar" aria-hidden="true">
        <span className="compact-tps-bar-fill" style={{ width: `${fillPct}%` }} />
      </span>
      {max > 0 && (
        <span className="compact-tps-peak">max {formatTps(max)}</span>
      )}
    </span>
  )
}
