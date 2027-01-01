import {
  ChevronRight,
  Cpu,
  Fan,
  Gauge,
  HardDrive,
  MemoryStick,
  RefreshCw,
  Server,
  Thermometer,
  X,
  Zap,
} from 'lucide-react'
import { memo, useEffect, useState } from 'react'
import { formatTimeShort } from '../format'
import type { GpuStats, SystemStatsSnapshot } from '../types'

function formatBytesGiB(bytes: number | null | undefined, compact = false): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes < 0) return '—'
  const gib = bytes / (1024 ** 3)
  if (gib >= 1024) {
    return `${(gib / 1024).toFixed(compact ? 1 : 2)}${compact ? 'T' : ' TiB'}`
  }
  if (gib >= 100) {
    return `${gib.toFixed(0)}${compact ? 'G' : ' GiB'}`
  }
  if (gib >= 1) {
    return `${gib.toFixed(1)}${compact ? 'G' : ' GiB'}`
  }
  const mib = bytes / (1024 ** 2)
  return `${mib.toFixed(0)}${compact ? 'M' : ' MiB'}`
}

function formatMbGiB(mb: number | null | undefined, compact = false): string {
  if (mb == null || !Number.isFinite(mb) || mb < 0) return '—'
  if (mb >= 1024) {
    const gib = mb / 1024
    return `${gib >= 100 ? gib.toFixed(0) : gib.toFixed(1)}${compact ? 'G' : ' GiB'}`
  }
  return `${Math.round(mb)}${compact ? 'M' : ' MiB'}`
}

function formatUptime(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return '—'
  const total = Math.floor(seconds)
  const days = Math.floor(total / 86400)
  const hours = Math.floor((total % 86400) / 3600)
  const mins = Math.floor((total % 3600) / 60)
  if (days > 0) return `${days}d ${hours}h`
  if (hours > 0) return `${hours}h ${mins}m`
  return `${mins}m`
}

function usageTone(pct: number | null | undefined): 'emerald' | 'cobalt' | 'amber' | 'crimson' {
  if (pct == null || !Number.isFinite(pct)) return 'cobalt'
  if (pct >= 90) return 'crimson'
  if (pct >= 75) return 'amber'
  return 'emerald'
}

function tempTone(
  tempC: number | null | undefined,
  sensor?: string | null,
): 'emerald' | 'amber' | 'crimson' | 'slate' {
  if (tempC == null || !Number.isFinite(tempC)) return 'slate'
  const isHotspot = sensor === 'hotspot' || sensor === 'junction'
  if (tempC >= (isHotspot ? 92 : 82)) return 'crimson'
  if (tempC >= (isHotspot ? 78 : 68)) return 'amber'
  return 'emerald'
}

function formatGpuTempTooltip(gpu: GpuStats): string {
  const parts: string[] = []
  if (gpu.temperature_c != null) {
    const primaryLabel =
      gpu.temperature_sensor && gpu.temperature_sensor !== 'gpu'
        ? `GPU ${gpu.temperature_sensor}`
        : 'GPU temperature'
    parts.push(`${primaryLabel}: ${gpu.temperature_c.toFixed(0)}°C`)
  }
  if (gpu.temperature_edge_c != null && gpu.temperature_sensor !== 'edge') {
    parts.push(`edge: ${gpu.temperature_edge_c.toFixed(0)}°C`)
  }
  if (gpu.temperature_memory_c != null) {
    parts.push(`mem: ${gpu.temperature_memory_c.toFixed(0)}°C`)
  }
  return parts.length > 0 ? parts.join(' · ') : 'GPU temperature'
}

function MetricSparkline({
  points,
  tone,
  label,
}: {
  points: number[]
  tone: 'emerald' | 'cobalt' | 'amber' | 'crimson' | 'teal'
  label: string
}) {
  if (points.length < 2) return null
  const w = 148
  const h = 28
  const padY = 3
  const stepX = w / Math.max(1, points.length - 1)

  const coords = points.map((pt, i) => {
    const clamped = Math.max(0, Math.min(100, pt))
    const x = i * stepX
    const y = h - padY - (clamped / 100) * (h - padY * 2)
    return { x, y }
  })

  const linePath = coords
    .map((c, i) => `${i === 0 ? 'M' : 'L'} ${c.x.toFixed(1)} ${c.y.toFixed(1)}`)
    .join(' ')
  const areaPath = `${linePath} L ${w.toFixed(1)} ${h} L 0 ${h} Z`

  return (
    <svg
      viewBox={`0 0 ${w} ${h}`}
      className={`sys-sparkline tone-${tone}`}
      role="img"
      aria-label={label}
    >
      <path d={areaPath} className="sys-sparkline-area" />
      <path d={linePath} className="sys-sparkline-line" />
    </svg>
  )
}

function GpuTelemetryCard({ gpu }: { gpu: GpuStats }) {
  const util = gpu.utilization_percent
  const vramPct = gpu.vram_percent
  const vendorLabel = gpu.vendor === 'nvidia' ? 'NVIDIA' : gpu.vendor === 'amd' ? 'AMD' : gpu.vendor.toUpperCase()
  const tTone = tempTone(gpu.temperature_c, gpu.temperature_sensor)
  const uTone = usageTone(util)
  const vTone = usageTone(vramPct)

  const powerPct =
    gpu.power_draw_w != null && gpu.power_limit_w != null && gpu.power_limit_w > 0
      ? Math.min(100, Math.round((gpu.power_draw_w / gpu.power_limit_w) * 100))
      : null

  return (
    <div className="sys-gpu-card" data-gpu-id={gpu.id}>
      <div className="sys-gpu-header">
        <div className="sys-gpu-title-wrap">
          <span className={`badge badge-${gpu.vendor === 'nvidia' ? 'emerald' : 'crimson'} mono`}>
            {vendorLabel} #{gpu.index}
          </span>
          <span className="sys-gpu-name" title={gpu.name}>
            {gpu.name}
          </span>
        </div>
        <div className="sys-gpu-badges">
          {gpu.temperature_c != null && (
            <span
              className={`badge badge-${tTone} mono`}
              title={formatGpuTempTooltip(gpu)}
            >
              <Thermometer size={11} />
              {gpu.temperature_c.toFixed(0)}°C
            </span>
          )}
          <span className="badge badge-slate mono" title={`Telemetry source: ${gpu.source}`}>
            {gpu.source}
          </span>
        </div>
      </div>

      <div className="sys-gpu-metrics">
        {/* Core utilization */}
        <div className="sys-metric-block">
          <div className="sys-metric-top">
            <span className="sys-metric-label">
              <Gauge size={12} />
              GPU util
            </span>
            <span className="sys-metric-value mono">
              {util != null ? `${util.toFixed(0)}%` : '—'}
            </span>
          </div>
          <div className="progress-track">
            <div
              className={`progress-fill ${uTone}`}
              style={{ width: `${Math.max(0, Math.min(100, util ?? 0))}%` }}
            />
          </div>
          <div className="sys-metric-sub mono">
            {gpu.clock_mhz != null ? `${Math.round(gpu.clock_mhz)} MHz` : 'Clock —'}
            {gpu.memory_utilization_percent != null
              ? ` · mem ctrl ${gpu.memory_utilization_percent.toFixed(0)}%`
              : ''}
          </div>
        </div>

        {/* VRAM */}
        <div className="sys-metric-block">
          <div className="sys-metric-top">
            <span className="sys-metric-label">
              <MemoryStick size={12} />
              VRAM
            </span>
            <span className="sys-metric-value mono">
              {vramPct != null ? `${vramPct.toFixed(0)}%` : '—'}
            </span>
          </div>
          <div className="progress-track">
            <div
              className={`progress-fill ${vTone}`}
              style={{ width: `${Math.max(0, Math.min(100, vramPct ?? 0))}%` }}
            />
          </div>
          <div className="sys-metric-sub mono">
            {gpu.memory_used_mb != null && gpu.memory_total_mb != null
              ? `${formatMbGiB(gpu.memory_used_mb)} / ${formatMbGiB(gpu.memory_total_mb)}`
              : 'VRAM —'}
          </div>
        </div>

        {/* Sparkline */}
        {gpu.history.length >= 2 && (
          <div className="sys-gpu-spark-col">
            <div className="sys-metric-label" style={{ marginBottom: 4 }}>
              Utilization trend
            </div>
            <MetricSparkline
              points={gpu.history}
              tone={gpu.vendor === 'nvidia' ? 'emerald' : 'crimson'}
              label={`${gpu.name} utilization trend`}
            />
          </div>
        )}
      </div>

      {/* Bottom strip: Power, Fan, Clock */}
      <div className="sys-gpu-footer mono">
        <span className="sys-gpu-chip" title="GPU board power draw">
          <Zap size={12} />
          {gpu.power_draw_w != null
            ? gpu.power_limit_w != null
              ? `${gpu.power_draw_w.toFixed(0)}W / ${gpu.power_limit_w.toFixed(0)}W${
                  powerPct != null ? ` (${powerPct}%)` : ''
                }`
              : `${gpu.power_draw_w.toFixed(0)}W`
            : 'Power —'}
        </span>
        <span className="sys-gpu-chip" title="GPU fan speed">
          <Fan size={12} />
          {gpu.fan_speed_percent != null ? `Fan ${gpu.fan_speed_percent.toFixed(0)}%` : 'Fan —'}
        </span>
        {gpu.clock_mhz != null && (
          <span className="sys-gpu-chip" title="Current graphics clock">
            {Math.round(gpu.clock_mhz)} MHz
          </span>
        )}
        {gpu.temperature_edge_c != null && gpu.temperature_sensor !== 'edge' && (
          <span className="sys-gpu-chip" title="GPU die edge temperature">
            Edge {gpu.temperature_edge_c.toFixed(0)}°C
          </span>
        )}
        {gpu.temperature_memory_c != null && (
          <span className="sys-gpu-chip" title="GPU memory temperature">
            Mem {gpu.temperature_memory_c.toFixed(0)}°C
          </span>
        )}
      </div>
    </div>
  )
}

interface ServerStatsPanelProps {
  stats: SystemStatsSnapshot | null
  connected: boolean
  onRefresh?: () => void
  refreshing?: boolean
  panelId?: string
  onClose?: () => void
}

export function ServerStatsPanel({
  stats,
  connected,
  onRefresh,
  refreshing = false,
  panelId = 'server-telemetry-panel',
  onClose,
}: ServerStatsPanelProps) {
  if (!stats) {
    return (
      <div className="panel" id={panelId}>
        <div className="panel-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <Server size={15} />
            <h2 className="panel-title">Server telemetry</h2>
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <span className="badge badge-slate">Waiting for metrics…</span>
            {onClose && (
              <button
                type="button"
                className="btn btn-sm btn-icon btn-ghost"
                onClick={onClose}
                aria-label="Close server telemetry details"
              >
                <X size={14} />
              </button>
            )}
          </div>
        </div>
        <div className="panel-body" style={{ color: 'var(--text-muted)', fontSize: 13 }}>
          Collecting host CPU, memory, thermal, and GPU readings…
        </div>
      </div>
    )
  }

  const cpuPct = stats.cpu.usage_percent
  const memPct = stats.memory.usage_percent
  const diskPct = stats.disk.usage_percent
  const cpuTempTone = tempTone(stats.cpu.temperature_c)

  const coreSummary = stats.cpu.physical_cores
    ? `${stats.cpu.physical_cores}c / ${stats.cpu.logical_cores}t`
    : `${stats.cpu.logical_cores} cores`

  return (
    <div className="panel" id={panelId} aria-label="Server telemetry">
      <div className="panel-header">
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0, flexWrap: 'wrap' }}>
          <Server size={15} />
          <h2 className="panel-title">Server telemetry</h2>
          <span className="badge badge-slate mono" title={stats.platform}>
            {stats.hostname}
          </span>
          {stats.uptime_seconds != null && (
            <span className="mono sys-header-meta">up {formatUptime(stats.uptime_seconds)}</span>
          )}
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
          {stats.simulated ? (
            <span
              className="badge badge-amber"
              title="Simulated telemetry in demo mode"
            >
              Simulated
            </span>
          ) : (
            <span
              className={`badge badge-${connected ? 'emerald' : 'slate'} mono`}
              title={`Last sampled at ${formatTimeShort(stats.collected_at)}`}
            >
              {connected && <span className="sys-live-dot" />}
              {connected ? 'Live' : 'Stale'}
            </span>
          )}
          {onRefresh && (
            <button
              type="button"
              className="btn btn-sm btn-icon"
              onClick={onRefresh}
              disabled={refreshing}
              title="Refresh server telemetry now"
              aria-label="Refresh server telemetry"
            >
              <RefreshCw size={13} className={refreshing ? 'spin' : ''} />
            </button>
          )}
          {onClose && (
            <button
              type="button"
              className="btn btn-sm btn-icon btn-ghost"
              onClick={onClose}
              title="Close details"
              aria-label="Close server telemetry details"
            >
              <X size={14} />
            </button>
          )}
        </div>
      </div>

      <div className="panel-body" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
        {/* Host CPU, Memory, Disk row */}
        <div className="sys-host-grid">
          {/* CPU card */}
          <div className="sys-card" id="sys-cpu-card">
            <div className="sys-card-top">
              <div className="sys-card-label">
                <Cpu size={14} color="var(--tone-cobalt-fg)" />
                <span>CPU</span>
              </div>
              {stats.cpu.temperature_c != null ? (
                <span
                  className={`badge badge-${cpuTempTone} mono`}
                  title={
                    stats.cpu.temperature_sensor
                      ? `CPU thermal sensor: ${stats.cpu.temperature_sensor}`
                      : 'CPU package temperature'
                  }
                >
                  <Thermometer size={11} />
                  {stats.cpu.temperature_c.toFixed(1)}°C
                </span>
              ) : (
                <span className="mono sys-muted-tag" title="No CPU thermal sensor exposed by host">
                  Temp N/A
                </span>
              )}
            </div>

            <div className="sys-card-main">
              <div className="sys-big-value mono">
                {cpuPct != null ? `${cpuPct.toFixed(1)}%` : '—'}
              </div>
              <MetricSparkline
                points={stats.cpu.history}
                tone="cobalt"
                label="CPU usage trend"
              />
            </div>

            <div className="progress-track">
              <div
                className={`progress-fill ${usageTone(cpuPct)}`}
                style={{ width: `${Math.max(0, Math.min(100, cpuPct ?? 0))}%` }}
              />
            </div>

            <div className="sys-card-meta mono">
              <span>
                {coreSummary}
                {stats.cpu.frequency_mhz != null ? ` · ${(stats.cpu.frequency_mhz / 1000).toFixed(2)} GHz` : ''}
              </span>
              {stats.cpu.load_avg && (
                <span title="1m / 5m / 15m load average">
                  load {stats.cpu.load_avg.map((v) => v.toFixed(2)).join(' ')}
                </span>
              )}
            </div>
            {stats.cpu.model_name && (
              <div className="sys-card-footnote" title={stats.cpu.model_name}>
                {stats.cpu.model_name}
              </div>
            )}
          </div>

          {/* Memory card */}
          <div className="sys-card" id="sys-memory-card">
            <div className="sys-card-top">
              <div className="sys-card-label">
                <MemoryStick size={14} color="var(--tone-teal-fg)" />
                <span>Memory</span>
              </div>
              {stats.memory.swap_total_bytes != null && stats.memory.swap_total_bytes > 0 && (
                <span className="mono sys-muted-tag" title="Swap usage">
                  Swap {stats.memory.swap_percent?.toFixed(0) ?? 0}%
                </span>
              )}
            </div>

            <div className="sys-card-main">
              <div className="sys-big-value mono">
                {memPct != null ? `${memPct.toFixed(1)}%` : '—'}
              </div>
              <MetricSparkline
                points={stats.memory.history}
                tone="teal"
                label="Memory usage trend"
              />
            </div>

            <div className="progress-track">
              <div
                className={`progress-fill ${usageTone(memPct)}`}
                style={{ width: `${Math.max(0, Math.min(100, memPct ?? 0))}%` }}
              />
            </div>

            <div className="sys-card-meta mono">
              <span>
                {formatBytesGiB(stats.memory.used_bytes)} / {formatBytesGiB(stats.memory.total_bytes)}
              </span>
              <span>{formatBytesGiB(stats.memory.available_bytes)} free</span>
            </div>
            {stats.memory.swap_total_bytes != null && stats.memory.swap_total_bytes > 0 && (
              <div className="sys-card-footnote mono">
                Swap {formatBytesGiB(stats.memory.swap_used_bytes)} /{' '}
                {formatBytesGiB(stats.memory.swap_total_bytes)}
              </div>
            )}
          </div>

          {/* Disk card */}
          <div className="sys-card sys-card-disk" id="sys-disk-card">
            <div className="sys-card-top">
              <div className="sys-card-label">
                <HardDrive size={14} color="var(--tone-slate-fg)" />
                <span>Disk</span>
              </div>
              <span className="mono sys-muted-tag" title={stats.disk.path}>
                {stats.disk.path.length > 18 ? `…${stats.disk.path.slice(-17)}` : stats.disk.path}
              </span>
            </div>

            <div className="sys-card-main">
              <div className="sys-big-value mono">
                {diskPct != null ? `${diskPct.toFixed(0)}%` : '—'}
              </div>
            </div>

            <div className="progress-track">
              <div
                className={`progress-fill ${usageTone(diskPct)}`}
                style={{ width: `${Math.max(0, Math.min(100, diskPct ?? 0))}%` }}
              />
            </div>

            <div className="sys-card-meta mono">
              <span>
                {formatBytesGiB(stats.disk.used_bytes)} / {formatBytesGiB(stats.disk.total_bytes)}
              </span>
              <span>{formatBytesGiB(stats.disk.free_bytes)} free</span>
            </div>
            <div className="sys-card-footnote mono">{stats.platform}</div>
          </div>
        </div>

        {/* GPU section (NVIDIA / AMD) */}
        {stats.gpus.length > 0 ? (
          <div className="sys-gpu-section">
            <div className="sys-gpu-section-head">
              <span className="drawer-section-title" style={{ marginBottom: 0 }}>
                GPU Accelerators ({stats.gpus.length})
              </span>
              <span className="mono sys-muted-tag">
                {Array.from(new Set(stats.gpus.map((g) => g.source))).join(' · ')}
              </span>
            </div>
            <div
              className={`sys-gpu-grid ${stats.gpus.length === 1 ? 'single' : ''}`}
            >
              {stats.gpus.map((gpu) => (
                <GpuTelemetryCard key={gpu.id} gpu={gpu} />
              ))}
            </div>
          </div>
        ) : (
          <div className="sys-no-gpu-note">
            No NVIDIA (<code>nvidia-smi</code>) or AMD (<code>amd-smi</code> / <code>rocm-smi</code>)
            GPU detected on this host.
          </div>
        )}
      </div>
    </div>
  )
}

function MiniRadialGauge({
  percent,
  tone,
  label,
}: {
  percent: number | null | undefined
  tone: 'emerald' | 'cobalt' | 'amber' | 'crimson'
  label: string
}) {
  const clamped =
    percent != null && Number.isFinite(percent) ? Math.max(0, Math.min(100, percent)) : 0
  const r = 15.5
  const c = 2 * Math.PI * r
  const offset = c * (1 - clamped / 100)

  return (
    <div className="sys-mini-ring" aria-hidden="true" title={`${label}: ${percent != null ? `${percent.toFixed(0)}%` : 'N/A'}`}>
      <svg viewBox="0 0 38 38" className="sys-mini-ring-svg">
        <circle cx="19" cy="19" r={r} className="sys-mini-ring-track" />
        <circle
          cx="19"
          cy="19"
          r={r}
          className={`sys-mini-ring-fill tone-${tone}`}
          strokeDasharray={c}
          strokeDashoffset={offset}
          transform="rotate(-90 19 19)"
        />
      </svg>
      <span className="sys-mini-ring-val mono">
        {percent != null && Number.isFinite(percent) ? `${Math.round(percent)}%` : '—'}
      </span>
    </div>
  )
}

function shortGpuLabel(gpu: GpuStats): string {
  const cleaned = gpu.name
    .replace(/^NVIDIA\s+GeForce\s+/i, '')
    .replace(/^NVIDIA\s+/i, '')
    .replace(/^AMD\s+Radeon\s+/i, '')
    .trim()
  return cleaned.length > 20 ? `${cleaned.slice(0, 19)}…` : cleaned
}

export const ServerTelemetryGaugeBar = memo(function ServerTelemetryGaugeBar({
  stats,
  connected,
  onRefresh,
  refreshing = false,
}: Omit<ServerStatsPanelProps, 'panelId' | 'onClose'>) {
  const [detailsOpen, setDetailsOpen] = useState(false)

  useEffect(() => {
    if (!detailsOpen) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        setDetailsOpen(false)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [detailsOpen])

  if (!stats) {
    return (
      <div className="panel sys-gauge-bar-panel" id="server-telemetry-panel">
        <div className="sys-gauge-bar-loading">
          <Server size={14} color="var(--text-muted)" />
          <span style={{ fontWeight: 600, fontSize: 12.5 }}>Host telemetry</span>
          <span style={{ color: 'var(--text-muted)', fontSize: 12 }}>
            Collecting CPU, memory, disk, and GPU readings…
          </span>
        </div>
      </div>
    )
  }

  const cpuPct = stats.cpu.usage_percent
  const memPct = stats.memory.usage_percent
  const diskPct = stats.disk.usage_percent
  const cpuTemp = stats.cpu.temperature_c

  return (
    <>
      <div
        className="panel sys-gauge-bar-panel"
        id="server-telemetry-panel"
        aria-label="Server telemetry gauges"
      >
        <div className="sys-gauge-bar-inner">
          <div className="sys-gauge-bar-items">
            {/* CPU Gauge */}
            <button
              type="button"
              className="sys-mini-gauge-btn"
              onClick={() => setDetailsOpen(true)}
              title="Click for full CPU, memory, disk & GPU telemetry"
            >
              <MiniRadialGauge percent={cpuPct} tone={usageTone(cpuPct)} label="CPU" />
              <div className="sys-mini-gauge-meta">
                <div className="sys-mini-gauge-head">
                  <Cpu size={12} color="var(--tone-cobalt-fg)" />
                  <span className="sys-mini-gauge-title">CPU</span>
                  {cpuTemp != null && (
                    <span className={`sys-mini-temp mono tone-${tempTone(cpuTemp)}`}>
                      {Math.round(cpuTemp)}°C
                    </span>
                  )}
                </div>
                <div className="sys-mini-gauge-sub mono">
                  {stats.cpu.physical_cores
                    ? `${stats.cpu.physical_cores}c/${stats.cpu.logical_cores}t`
                    : `${stats.cpu.logical_cores}c`}
                  {stats.cpu.frequency_mhz != null
                    ? ` · ${(stats.cpu.frequency_mhz / 1000).toFixed(1)}GHz`
                    : ''}
                </div>
              </div>
            </button>

            {/* Memory Gauge */}
            <button
              type="button"
              className="sys-mini-gauge-btn"
              onClick={() => setDetailsOpen(true)}
              title="Click for full host memory & swap details"
            >
              <MiniRadialGauge percent={memPct} tone={usageTone(memPct)} label="Memory" />
              <div className="sys-mini-gauge-meta">
                <div className="sys-mini-gauge-head">
                  <MemoryStick size={12} color="var(--tone-teal-fg)" />
                  <span className="sys-mini-gauge-title">RAM</span>
                </div>
                <div className="sys-mini-gauge-sub mono">
                  {formatBytesGiB(stats.memory.used_bytes, true)}/
                  {formatBytesGiB(stats.memory.total_bytes, true)}
                </div>
              </div>
            </button>

            {/* Disk Gauge */}
            <button
              type="button"
              className="sys-mini-gauge-btn"
              onClick={() => setDetailsOpen(true)}
              title={`Disk ${stats.disk.path} — click for details`}
            >
              <MiniRadialGauge percent={diskPct} tone={usageTone(diskPct)} label="Disk" />
              <div className="sys-mini-gauge-meta">
                <div className="sys-mini-gauge-head">
                  <HardDrive size={12} color="var(--tone-slate-fg)" />
                  <span className="sys-mini-gauge-title">Disk</span>
                </div>
                <div className="sys-mini-gauge-sub mono">
                  {formatBytesGiB(stats.disk.free_bytes, true)} free
                </div>
              </div>
            </button>

            {/* GPU Gauges */}
            {stats.gpus.map((gpu) => {
              const vramPct =
                gpu.memory_used_mb != null && gpu.memory_total_mb
                  ? (gpu.memory_used_mb / gpu.memory_total_mb) * 100
                  : null
              const ringPct = gpu.utilization_percent ?? vramPct
              return (
                <button
                  key={gpu.id}
                  type="button"
                  className="sys-mini-gauge-btn is-gpu"
                  onClick={() => setDetailsOpen(true)}
                  title={`${gpu.name} — click for full GPU telemetry`}
                >
                  <MiniRadialGauge
                    percent={ringPct}
                    tone={usageTone(ringPct)}
                    label={gpu.name}
                  />
                  <div className="sys-mini-gauge-meta">
                    <div className="sys-mini-gauge-head">
                      <Gauge size={12} color="var(--tone-emerald-fg)" />
                      <span className="sys-mini-gauge-title" title={gpu.name}>
                        {stats.gpus.length > 1 ? `GPU ${gpu.index}` : shortGpuLabel(gpu)}
                      </span>
                      {gpu.temperature_c != null && (
                        <span
                          className={`sys-mini-temp mono tone-${tempTone(
                            gpu.temperature_c,
                            gpu.temperature_sensor,
                          )}`}
                        >
                          {Math.round(gpu.temperature_c)}°C
                        </span>
                      )}
                    </div>
                    <div className="sys-mini-gauge-sub mono">
                      {gpu.memory_used_mb != null && gpu.memory_total_mb != null
                        ? `${formatMbGiB(gpu.memory_used_mb, true)}/${formatMbGiB(gpu.memory_total_mb, true)}`
                        : 'GPU'}
                      {gpu.power_draw_w != null ? ` · ${Math.round(gpu.power_draw_w)}W` : ''}
                    </div>
                  </div>
                </button>
              )
            })}
          </div>

          <div className="sys-gauge-bar-actions">
            <span
              className={`badge badge-${stats.simulated ? 'amber' : connected ? 'emerald' : 'slate'} mono`}
              title={
                stats.simulated
                  ? 'Simulated telemetry in demo mode'
                  : `${stats.hostname} · sampled ${formatTimeShort(stats.collected_at)}`
              }
            >
              {!stats.simulated && connected && <span className="sys-live-dot" />}
              {stats.simulated ? 'Demo' : stats.hostname}
            </span>
            <button
              id="btn-server-telemetry-details"
              type="button"
              className="btn btn-sm"
              onClick={() => setDetailsOpen(true)}
              aria-haspopup="dialog"
              aria-expanded={detailsOpen}
            >
              <span>Details</span>
              <ChevronRight size={13} />
            </button>
          </div>
        </div>
      </div>

      {detailsOpen && (
        <div
          className="modal-backdrop sys-telemetry-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label="Server telemetry details"
          onClick={(e) => {
            if (e.target === e.currentTarget) setDetailsOpen(false)
          }}
        >
          <div className="sys-telemetry-popover-card">
            <ServerStatsPanel
              stats={stats}
              connected={connected}
              onRefresh={onRefresh}
              refreshing={refreshing}
              panelId="server-telemetry-modal-panel"
              onClose={() => setDetailsOpen(false)}
            />
          </div>
        </div>
      )}
    </>
  )
})

interface CompactServerStatsStripProps {
  stats: SystemStatsSnapshot | null
  onOpenMonitor: () => void
}

export const CompactServerStatsStrip = memo(function CompactServerStatsStrip({
  stats,
  onOpenMonitor,
}: CompactServerStatsStripProps) {
  if (!stats) return null

  const cpuPct = stats.cpu.usage_percent
  const cpuTemp = stats.cpu.temperature_c
  const memPct = stats.memory.usage_percent
  const primaryGpu = stats.gpus[0] ?? null
  const extraGpuCount = Math.max(0, stats.gpus.length - 1)

  const tooltipParts = [
    `Host: ${stats.hostname}`,
    cpuPct != null
      ? `CPU: ${cpuPct.toFixed(1)}%${
          cpuTemp != null
            ? ` (${cpuTemp.toFixed(0)}°C${stats.cpu.temperature_sensor ? ` · ${stats.cpu.temperature_sensor}` : ''})`
            : ''
        }`
      : null,
    memPct != null
      ? `RAM: ${formatBytesGiB(stats.memory.used_bytes, true)}/${formatBytesGiB(stats.memory.total_bytes, true)} (${memPct.toFixed(0)}%)`
      : null,
    primaryGpu
      ? `GPU: ${primaryGpu.name}${
          primaryGpu.utilization_percent != null ? ` ${primaryGpu.utilization_percent.toFixed(0)}%` : ''
        }${
          primaryGpu.temperature_c != null
            ? ` · ${primaryGpu.temperature_c.toFixed(0)}°C${
                primaryGpu.temperature_sensor && primaryGpu.temperature_sensor !== 'gpu'
                  ? ` ${primaryGpu.temperature_sensor}`
                  : ''
              }`
            : ''
        }${
          primaryGpu.temperature_memory_c != null
            ? ` / mem ${primaryGpu.temperature_memory_c.toFixed(0)}°C`
            : ''
        }${
          primaryGpu.memory_used_mb != null && primaryGpu.memory_total_mb != null
            ? ` · ${formatMbGiB(primaryGpu.memory_used_mb, true)}/${formatMbGiB(primaryGpu.memory_total_mb, true)}`
            : ''
        }`
      : null,
  ].filter(Boolean)

  return (
    <button
      id="subnav-server-stats"
      type="button"
      className="compact-sys-strip mono"
      onClick={onOpenMonitor}
      title={`${tooltipParts.join(' · ')} — Click to open Server Telemetry`}
      aria-label="Open live server telemetry"
    >
      <span className="compact-sys-item">
        <Cpu size={12} />
        <span>CPU {cpuPct != null ? `${Math.round(cpuPct)}%` : '—'}</span>
        {cpuTemp != null && (
          <span className={`compact-sys-temp tone-${tempTone(cpuTemp)}`}>
            {Math.round(cpuTemp)}°C
          </span>
        )}
      </span>

      <span className="compact-sys-sep" aria-hidden="true" />

      <span className="compact-sys-item">
        <MemoryStick size={12} />
        <span>RAM {memPct != null ? `${Math.round(memPct)}%` : '—'}</span>
      </span>

      {primaryGpu && (
        <>
          <span className="compact-sys-sep" aria-hidden="true" />
          <span className="compact-sys-item">
            <Gauge size={12} />
            <span>
              GPU{extraGpuCount > 0 ? `×${stats.gpus.length}` : ''}{' '}
              {primaryGpu.utilization_percent != null
                ? `${Math.round(primaryGpu.utilization_percent)}%`
                : '—'}
            </span>
            {primaryGpu.temperature_c != null && (
              <span
                className={`compact-sys-temp tone-${tempTone(
                  primaryGpu.temperature_c,
                  primaryGpu.temperature_sensor,
                )}`}
              >
                {Math.round(primaryGpu.temperature_c)}°C
              </span>
            )}
          </span>
        </>
      )}
    </button>
  )
})
