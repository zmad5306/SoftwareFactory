import {
  AlertOctagon,
  GitBranch,
  GitMerge,
  Maximize2,
  Play,
  ZoomIn,
  ZoomOut,
} from 'lucide-react'
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { BUCKET_META, isIssueUnready } from '../format'
import type { BoardIssue, BoardPayload } from '../types'
import { EdgeDock, type EdgeDockTab } from './EdgeDock'
import { HumanText } from './HumanText'

type DagDockTab = 'inspector' | 'blockers'

interface DependencyGraphViewProps {
  board: BoardPayload
  demoMode: boolean
  workerBusy: boolean
  activeRunsByIssue?: Record<number, string>
  onOpenRunInMonitor?: (runId: string) => void
  onSelectIssue: (issueNumber: number) => void
  onRunIssue: (issueNumber: number, forceRework: boolean) => void
  onDemoMergePr: (issueNumber: number) => void
}

interface PositionedNode {
  issue: BoardIssue
  x: number
  y: number
  layer: number
}

const NODE_W = 228
const NODE_H = 82
const COL_GAP = 84
const ROW_GAP = 26
const PAD_X = 36
const PAD_Y = 36

function computeDagLayout(issues: BoardIssue[]): {
  nodes: PositionedNode[]
  width: number
  height: number
} {
  const byNum = new Map<number, BoardIssue>()
  issues.forEach((i) => byNum.set(i.number, i))

  // Compute topological depth (longest path from root dependencies).
  const depthCache = new Map<number, number>()
  const visiting = new Set<number>()

  const getDepth = (num: number): number => {
    if (depthCache.has(num)) return depthCache.get(num)!
    if (visiting.has(num)) return 0
    visiting.add(num)
    const issue = byNum.get(num)
    if (!issue) return 0
    const deps = issue.depends_on.filter((d) => byNum.has(d))
    const depth = deps.length === 0 ? 0 : 1 + Math.max(...deps.map(getDepth))
    visiting.delete(num)
    depthCache.set(num, depth)
    return depth
  }

  const layers = new Map<number, BoardIssue[]>()
  for (const issue of issues) {
    const d = getDepth(issue.number)
    const arr = layers.get(d) || []
    arr.push(issue)
    layers.set(d, arr)
  }

  const sortedLayerKeys = Array.from(layers.keys()).sort((a, b) => a - b)
  const nodes: PositionedNode[] = []
  let maxRows = 1

  for (const layerIdx of sortedLayerKeys) {
    const colIssues = (layers.get(layerIdx) || []).sort(
      (a, b) => a.priority_rank - b.priority_rank || a.number - b.number,
    )
    maxRows = Math.max(maxRows, colIssues.length)
  }

  const totalHeight = PAD_Y * 2 + maxRows * NODE_H + Math.max(0, maxRows - 1) * ROW_GAP

  for (const layerIdx of sortedLayerKeys) {
    const colIssues = layers.get(layerIdx) || []
    const colHeight = colIssues.length * NODE_H + Math.max(0, colIssues.length - 1) * ROW_GAP
    const startY = Math.max(PAD_Y, (totalHeight - colHeight) / 2)

    colIssues.forEach((issue, rowIdx) => {
      nodes.push({
        issue,
        layer: layerIdx,
        x: PAD_X + layerIdx * (NODE_W + COL_GAP),
        y: startY + rowIdx * (NODE_H + ROW_GAP),
      })
    })
  }

  const totalWidth =
    PAD_X * 2 +
    Math.max(1, sortedLayerKeys.length) * NODE_W +
    Math.max(0, sortedLayerKeys.length - 1) * COL_GAP

  return { nodes, width: totalWidth, height: Math.max(460, totalHeight) }
}

function collectChain(
  start: number,
  issuesByNum: Map<number, BoardIssue>,
  direction: 'up' | 'down',
): Set<number> {
  const visited = new Set<number>()
  const queue = [start]
  while (queue.length > 0) {
    const cur = queue.shift()!
    const issue = issuesByNum.get(cur)
    if (!issue) continue
    const neighbors = direction === 'up' ? issue.depends_on : issue.dependents
    for (const n of neighbors) {
      if (!visited.has(n) && issuesByNum.has(n)) {
        visited.add(n)
        queue.push(n)
      }
    }
  }
  return visited
}

export const DependencyGraphView = memo(function DependencyGraphView({
  board,
  demoMode,
  workerBusy,
  activeRunsByIssue,
  onOpenRunInMonitor,
  onSelectIssue,
  onRunIssue,
  onDemoMergePr,
}: DependencyGraphViewProps) {
  const [showSubIssues, setShowSubIssues] = useState(false)
  const [selectedNum, setSelectedNum] = useState<number | null>(() => {
    const idSet = new Set(board.issues.map((i) => i.number))
    const primary = board.issues.filter((i) => !(i.split_from != null && idSet.has(i.split_from)))
    const pool = primary.length > 0 ? primary : board.issues
    const active =
      pool.find((i) => i.bucket === 'in_progress') ||
      pool.find((i) => i.bucket === 'waiting_on_dependencies') ||
      pool.find((i) => i.depends_on.length > 0 || i.dependents.length > 0)
    return active?.number ?? pool[0]?.number ?? null
  })
  const [onlyBlockers, setOnlyBlockers] = useState(false)
  const [connectedOnly, setConnectedOnly] = useState(() => board.edges.length > 0)
  const [phaseFilter, setPhaseFilter] = useState<string>('ALL')
  const [dockTab, setDockTab] = useState<DagDockTab | null>(null)
  const [vpSize, setVpSize] = useState({ width: 960, height: 560 })
  const [view, setView] = useState({ x: 12, y: 12, zoom: 0.75 })
  const viewportRef = useRef<HTMLDivElement | null>(null)
  const blockerIssues = useMemo(
    () =>
      board.issues.filter(
        (i) =>
          i.state === 'open' &&
          (i.bucket === 'blocked' ||
            i.bucket === 'needs_human' ||
            i.bucket === 'waiting_on_dependencies' ||
            i.bucket === 'changes_requested'),
      ),
    [board.issues],
  )
  const dragRef = useRef<{ startX: number; startY: number; origX: number; origY: number } | null>(
    null,
  )
  const pinchRef = useRef<{
    startDist: number
    origZoom: number
    origX: number
    origY: number
    anchorX: number
    anchorY: number
  } | null>(null)

  const phaseLabels = useMemo(() => {
    const phases = new Set<string>()
    for (const issue of board.issues) {
      for (const lbl of issue.labels) {
        if (/^phase[-_:]?\d+/i.test(lbl)) {
          phases.add(lbl)
        }
      }
    }
    return Array.from(phases).sort()
  }, [board.issues])

  const issuesByNum = useMemo(() => {
    const map = new Map<number, BoardIssue>()
    board.issues.forEach((i) => map.set(i.number, i))
    return map
  }, [board.issues])

  const hiddenSubIssueCount = useMemo(
    () =>
      board.issues.filter(
        (i) => i.split_from != null && issuesByNum.has(i.split_from),
      ).length,
    [board.issues, issuesByNum],
  )

  const visibleIssues = useMemo(() => {
    return board.issues.filter((issue) => {
      if (!showSubIssues && issue.split_from != null && issuesByNum.has(issue.split_from)) {
        return false
      }
      if (connectedOnly && issue.depends_on.length === 0 && issue.dependents.length === 0) {
        return false
      }
      if (phaseFilter !== 'ALL' && !issue.labels.includes(phaseFilter)) {
        return false
      }
      return true
    })
  }, [board.issues, connectedOnly, phaseFilter, showSubIssues, issuesByNum])

  const layout = useMemo(() => computeDagLayout(visibleIssues), [visibleIssues])
  const nodePosMap = useMemo(() => {
    const map = new Map<number, PositionedNode>()
    layout.nodes.forEach((n) => map.set(n.issue.number, n))
    return map
  }, [layout.nodes])

  const fitToViewport = useCallback(() => {
    const el = viewportRef.current
    if (!el) return
    const vw = el.clientWidth || 960
    const vh = el.clientHeight || 560
    setVpSize((prev) => (prev.width === vw && prev.height === vh ? prev : { width: vw, height: vh }))
    const scaleX = (vw - 24) / Math.max(1, layout.width)
    const scaleY = (vh - 24) / Math.max(1, layout.height)
    const nextZoom = Number(Math.max(0.25, Math.min(1.0, Math.min(scaleX, scaleY))).toFixed(3))
    const offsetX = Math.max(12, Math.round((vw - layout.width * nextZoom) / 2))
    const offsetY = Math.max(12, Math.round((vh - layout.height * nextZoom) / 2))
    setView({ x: offsetX, y: offsetY, zoom: nextZoom })
  }, [layout.width, layout.height])

  useEffect(() => {
    const el = viewportRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect
      if (!rect || rect.width <= 0 || rect.height <= 0) return
      const w = Math.round(rect.width)
      const h = Math.round(rect.height)
      setVpSize((prev) => (prev.width === w && prev.height === h ? prev : { width: w, height: h }))
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  useEffect(() => {
    fitToViewport()
  }, [fitToViewport])

  const zoomAtPoint = useCallback((factor: number, anchorX: number, anchorY: number) => {
    setView((prev) => {
      const nextZoom = Number(Math.max(0.25, Math.min(2.0, prev.zoom * factor)).toFixed(3))
      if (nextZoom === prev.zoom) return prev
      const ratio = nextZoom / prev.zoom
      return {
        zoom: nextZoom,
        x: anchorX - (anchorX - prev.x) * ratio,
        y: anchorY - (anchorY - prev.y) * ratio,
      }
    })
  }, [])

  // Non-passive wheel listener so Safari/Chrome prevent page scrolling and zoom smoothly toward cursor
  useEffect(() => {
    const el = viewportRef.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      e.preventDefault()
      const rect = el.getBoundingClientRect()
      const anchorX = e.clientX - rect.left
      const anchorY = e.clientY - rect.top
      const rawDelta =
        e.deltaMode === 1 ? e.deltaY * 24 : e.deltaMode === 2 ? e.deltaY * 240 : e.deltaY
      const clamped = Math.max(-120, Math.min(120, rawDelta))
      const sensitivity = e.ctrlKey ? 0.008 : 0.0022
      const factor = Math.exp(-clamped * sensitivity)
      zoomAtPoint(factor, anchorX, anchorY)
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [zoomAtPoint])

  const selectedIssue = selectedNum !== null ? issuesByNum.get(selectedNum) || null : null

  const { upstreamSet, downstreamSet } = useMemo(() => {
    if (selectedNum === null) {
      return { upstreamSet: new Set<number>(), downstreamSet: new Set<number>() }
    }
    return {
      upstreamSet: collectChain(selectedNum, issuesByNum, 'up'),
      downstreamSet: collectChain(selectedNum, issuesByNum, 'down'),
    }
  }, [selectedNum, issuesByNum])

  const handleMouseDown = (e: React.MouseEvent<HTMLDivElement>) => {
    if ((e.target as HTMLElement).closest('[data-dag-node]')) return
    dragRef.current = {
      startX: e.clientX,
      startY: e.clientY,
      origX: view.x,
      origY: view.y,
    }
  }

  const handleMouseMove = (e: React.MouseEvent<HTMLDivElement>) => {
    if (!dragRef.current) return
    const nextX = dragRef.current.origX + (e.clientX - dragRef.current.startX)
    const nextY = dragRef.current.origY + (e.clientY - dragRef.current.startY)
    setView((prev) => ({ ...prev, x: nextX, y: nextY }))
  }

  const handleMouseUp = () => {
    dragRef.current = null
  }

  const handleTouchStart = (e: React.TouchEvent<HTMLDivElement>) => {
    if (e.touches.length === 2) {
      dragRef.current = null
      const rect = viewportRef.current?.getBoundingClientRect()
      const dx = e.touches[0].clientX - e.touches[1].clientX
      const dy = e.touches[0].clientY - e.touches[1].clientY
      const midX = (e.touches[0].clientX + e.touches[1].clientX) / 2 - (rect?.left ?? 0)
      const midY = (e.touches[0].clientY + e.touches[1].clientY) / 2 - (rect?.top ?? 0)
      pinchRef.current = {
        startDist: Math.hypot(dx, dy) || 1,
        origZoom: view.zoom,
        origX: view.x,
        origY: view.y,
        anchorX: midX,
        anchorY: midY,
      }
      return
    }
    if (e.touches.length === 1) {
      if ((e.target as HTMLElement).closest('[data-dag-node]')) return
      const touch = e.touches[0]
      dragRef.current = {
        startX: touch.clientX,
        startY: touch.clientY,
        origX: view.x,
        origY: view.y,
      }
    }
  }

  const handleTouchMove = (e: React.TouchEvent<HTMLDivElement>) => {
    if (e.touches.length === 2 && pinchRef.current) {
      const dx = e.touches[0].clientX - e.touches[1].clientX
      const dy = e.touches[0].clientY - e.touches[1].clientY
      const dist = Math.hypot(dx, dy)
      const ratio = dist / pinchRef.current.startDist
      const nextZoom = Number(
        Math.max(0.25, Math.min(2.0, pinchRef.current.origZoom * ratio)).toFixed(3),
      )
      const scaleRatio = nextZoom / pinchRef.current.origZoom
      const { anchorX, anchorY, origX, origY } = pinchRef.current
      setView({
        zoom: nextZoom,
        x: anchorX - (anchorX - origX) * scaleRatio,
        y: anchorY - (anchorY - origY) * scaleRatio,
      })
      return
    }
    if (e.touches.length === 1 && dragRef.current) {
      const touch = e.touches[0]
      const nextX = dragRef.current.origX + (touch.clientX - dragRef.current.startX)
      const nextY = dragRef.current.origY + (touch.clientY - dragRef.current.startY)
      setView((prev) => ({ ...prev, x: nextX, y: nextY }))
    }
  }

  const handleTouchEnd = () => {
    dragRef.current = null
    pinchRef.current = null
  }

  const resetView = () => {
    fitToViewport()
  }

  const vbX = -view.x / view.zoom
  const vbY = -view.y / view.zoom
  const vbW = Math.max(1, vpSize.width / view.zoom)
  const vbH = Math.max(1, vpSize.height / view.zoom)

  const toneStroke = (tone: string): string => {
    const map: Record<string, string> = {
      amber: 'var(--tone-amber-fg)',
      emerald: 'var(--tone-emerald-fg)',
      cobalt: 'var(--tone-cobalt-fg)',
      teal: 'var(--tone-teal-fg)',
      ochre: 'var(--tone-ochre-fg)',
      crimson: 'var(--tone-crimson-fg)',
      sage: 'var(--tone-sage-fg)',
      slate: 'var(--tone-slate-fg)',
    }
    return map[tone] || 'var(--border-strong)'
  }

  return (
    <section aria-label="Dependency graph" className="cockpit-shell cockpit-viewport-shell">
      <div className="cockpit-cluster cockpit-viewport-frame">
        {/* Band 1: Unified Header + Filter & Zoom Controls */}
        <div className="cockpit-annunciator-bar">
          <div className="cockpit-header-primary">
            <div className="cockpit-header-id">
              <GitBranch size={15} color="var(--tone-cobalt-fg)" style={{ flexShrink: 0 }} />
              <h1 className="monitor-run-title">Dependency graph</h1>
              <span className="cockpit-mode-tag mono">
                {layout.nodes.length} nodes · {board.edges.length} edges
              </span>
              {blockerIssues.length > 0 && (
                <button
                  type="button"
                  className={`cockpit-retry-chip ${dockTab === 'blockers' ? 'is-active' : ''}`}
                  onClick={() => setDockTab((prev) => (prev === 'blockers' ? null : 'blockers'))}
                  title="Open blocked & waiting issues list"
                >
                  <AlertOctagon size={11} />
                  <span>{blockerIssues.length} blocked</span>
                </button>
              )}
            </div>

            <div className="cockpit-header-actions">
              <button
                type="button"
                className="btn btn-sm btn-icon"
                onClick={() => zoomAtPoint(1 / 1.2, vpSize.width / 2, vpSize.height / 2)}
                title="Zoom out"
              >
                <ZoomOut size={14} />
              </button>
              <span className="mono" style={{ fontSize: 11.5, minWidth: 38, textAlign: 'center' }}>
                {Math.round(view.zoom * 100)}%
              </span>
              <button
                type="button"
                className="btn btn-sm btn-icon"
                onClick={() => zoomAtPoint(1.2, vpSize.width / 2, vpSize.height / 2)}
                title="Zoom in"
              >
                <ZoomIn size={14} />
              </button>
              <button
                type="button"
                className="btn btn-sm"
                onClick={resetView}
                title="Reset pan and zoom"
              >
                <Maximize2 size={13} />
                <span>Fit</span>
              </button>
            </div>
          </div>

          <div className="cockpit-header-sub">
            <div className="dag-legend">
              <span className="legend-item">
                <span className="legend-line satisfied" />
                <span>Closed</span>
              </span>
              <span className="legend-item">
                <span className="legend-line unmet" />
                <span>Open blocker</span>
              </span>
              <button
                id="btn-dag-only-blockers"
                type="button"
                className={`toggle-chip ${onlyBlockers ? 'active' : ''}`}
                onClick={() => setOnlyBlockers((v) => !v)}
              >
                <AlertOctagon size={12} />
                <span>Highlight blockers</span>
              </button>
              <button
                id="btn-dag-connected-only"
                type="button"
                className={`toggle-chip ${connectedOnly ? 'active' : ''}`}
                onClick={() => setConnectedOnly((v) => !v)}
              >
                <span>{connectedOnly ? 'Connected only' : 'All issues'}</span>
              </button>
              {hiddenSubIssueCount > 0 && (
                <button
                  id="btn-dag-toggle-sub-issues"
                  type="button"
                  className={`toggle-chip ${showSubIssues ? 'active' : ''}`}
                  onClick={() => setShowSubIssues((v) => !v)}
                  title="Toggle internal sub-issues decomposed from parent stories"
                >
                  <span>
                    {showSubIssues
                      ? `Showing sub-issues (${hiddenSubIssueCount})`
                      : `Sub-issues (${hiddenSubIssueCount})`}
                  </span>
                </button>
              )}
              {phaseLabels.length > 0 && (
                <select
                  id="dag-phase-filter"
                  className="select"
                  aria-label="Filter dependencies by phase"
                  value={phaseFilter}
                  onChange={(e) => setPhaseFilter(e.target.value)}
                >
                  <option value="ALL">All phases</option>
                  {phaseLabels.map((ph) => (
                    <option key={ph} value={ph}>
                      {ph}
                    </option>
                  ))}
                </select>
              )}
            </div>

            <span className="cockpit-bay-sub" style={{ fontSize: 11 }}>
              Click node to inspect · Double-click to open · Drag to pan · Scroll to zoom
            </span>
          </div>
        </div>

        {/* Full-Bleed Zero-Scroll Graph Canvas */}
        <div
          ref={viewportRef}
          className="dag-viewport cockpit-dag-viewport"
          onMouseDown={handleMouseDown}
          onMouseMove={handleMouseMove}
          onMouseUp={handleMouseUp}
          onMouseLeave={handleMouseUp}
          onTouchStart={handleTouchStart}
          onTouchMove={handleTouchMove}
          onTouchEnd={handleTouchEnd}
          onTouchCancel={handleTouchEnd}
        >
          <svg
            width="100%"
            height="100%"
            viewBox={`${vbX} ${vbY} ${vbW} ${vbH}`}
            preserveAspectRatio="none"
            style={{ display: 'block' }}
            role="img"
            aria-label="Issue dependency directed acyclic graph"
          >
            <defs>
              <marker
                id="arrow-satisfied"
                viewBox="0 0 10 10"
                refX="8.5"
                refY="5"
                markerWidth="6"
                markerHeight="6"
                orient="auto-start-reverse"
              >
                <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="var(--tone-sage-fg)" />
              </marker>
              <marker
                id="arrow-unmet"
                viewBox="0 0 10 10"
                refX="8.5"
                refY="5"
                markerWidth="6"
                markerHeight="6"
                orient="auto-start-reverse"
              >
                <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="var(--tone-amber-fg)" />
              </marker>
            </defs>

            {/* Full-viewport opaque canvas backdrop prevents Safari SVG compositing ghost trails during zoom */}
            <rect x={vbX} y={vbY} width={vbW} height={vbH} fill="var(--bg-canvas)" />

              {/* Edges */}
              {board.edges.map((edge) => {
                const src = nodePosMap.get(edge.from)
                const dst = nodePosMap.get(edge.to)
                if (!src || !dst) return null

                const x1 = src.x + NODE_W
                const y1 = src.y + NODE_H / 2
                const x2 = dst.x
                const y2 = dst.y + NODE_H / 2
                const dx = Math.max(42, (x2 - x1) * 0.45)
                const pathD = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`

                const inSelectedChain =
                  selectedNum !== null &&
                  (edge.from === selectedNum ||
                    edge.to === selectedNum ||
                    (upstreamSet.has(edge.from) &&
                      (upstreamSet.has(edge.to) || edge.to === selectedNum)) ||
                    (downstreamSet.has(edge.to) &&
                      (downstreamSet.has(edge.from) || edge.from === selectedNum)))

                let opacity = 0.85
                if (onlyBlockers && edge.satisfied) opacity = 0.14
                else if (selectedNum !== null && !inSelectedChain) opacity = 0.22

                return (
                  <path
                    key={`${edge.from}->${edge.to}`}
                    d={pathD}
                    fill="none"
                    stroke={edge.satisfied ? 'var(--tone-sage-fg)' : 'var(--tone-amber-fg)'}
                    strokeWidth={inSelectedChain ? 2.4 : 1.7}
                    strokeDasharray={edge.satisfied ? undefined : '6 4'}
                    opacity={opacity}
                    markerEnd={edge.satisfied ? 'url(#arrow-satisfied)' : 'url(#arrow-unmet)'}
                  />
                )
              })}

              {/* Nodes */}
              {layout.nodes.map(({ issue, x, y }) => {
                const meta = BUCKET_META[issue.bucket]
                const isSelected = selectedNum === issue.number
                const isRelated =
                  isSelected || upstreamSet.has(issue.number) || downstreamSet.has(issue.number)
                const isBlockerFocus =
                  issue.bucket === 'blocked' ||
                  issue.bucket === 'needs_human' ||
                  issue.bucket === 'waiting_on_dependencies' ||
                  issue.bucket === 'changes_requested'

                let opacity = 1
                if (onlyBlockers && !isBlockerFocus) opacity = 0.3
                else if (selectedNum !== null && !isRelated) opacity = 0.4

                const accent = toneStroke(meta.tone)

                return (
                  <g
                    key={issue.number}
                    data-dag-node={issue.number}
                    transform={`translate(${x}, ${y})`}
                    style={{ cursor: 'pointer' }}
                    opacity={opacity}
                    onClick={() => {
                      setSelectedNum(issue.number)
                      setDockTab('inspector')
                    }}
                    onDoubleClick={() => onSelectIssue(issue.number)}
                  >
                    <rect
                      width={NODE_W}
                      height={NODE_H}
                      rx={8}
                      fill="var(--bg-surface)"
                      stroke={isSelected ? 'var(--text-primary)' : 'var(--border-strong)'}
                      strokeWidth={isSelected ? 2 : 1}
                    />
                    {/* Clean status left bar */}
                    <rect x={0} y={0} width={5} height={NODE_H} rx={2} fill={accent} />

                    <text
                      x={14}
                      y={21}
                      fill="var(--text-secondary)"
                      fontSize={11}
                      fontWeight={700}
                      fontFamily="var(--font-mono)"
                    >
                      #{issue.number} · {issue.priority}
                    </text>

                    <text
                      x={NODE_W - 10}
                      y={21}
                      textAnchor="end"
                      fill={accent}
                      fontSize={10.5}
                      fontWeight={700}
                      fontFamily="var(--font-sans)"
                    >
                      {issue.sub_issue_progress && issue.sub_issue_progress.total > 0
                        ? `${issue.sub_issue_progress.done}/${issue.sub_issue_progress.total} · ${meta.shortLabel}`
                        : meta.shortLabel}
                    </text>

                    <foreignObject x={12} y={27} width={NODE_W - 22} height={36}>
                      <div
                        style={{
                          fontSize: 12,
                          fontWeight: 600,
                          lineHeight: 1.28,
                          color: 'var(--text-primary)',
                          overflow: 'hidden',
                          display: '-webkit-box',
                          WebkitLineClamp: 2,
                          WebkitBoxOrient: 'vertical',
                        }}
                      >
                        {issue.title}
                      </div>
                    </foreignObject>

                    <text
                      x={14}
                      y={NODE_H - 9}
                      fill="var(--text-muted)"
                      fontSize={10.5}
                      fontFamily="var(--font-mono)"
                    >
                      {issue.unmet_dependencies.length > 0
                        ? `blocked by ${issue.unmet_dependencies.map((d) => `#${d}`).join(', ')}`
                        : issue.queue_position !== null
                          ? `queue #${issue.queue_position}`
                          : issue.dependents.length > 0
                            ? `unblocks ${issue.dependents.length}`
                            : issue.state}
                    </text>
                  </g>
                )
              })}
          </svg>
        </div>
      </div>

      {/* Right-Edge Resizable Dock: Node Inspector & Blockers List */}
      <EdgeDock<DagDockTab>
        ariaLabel="Dependency graph side panels"
        storageKey="vf-dag-dock-width"
        defaultWidth={380}
        activeTab={dockTab}
        onActiveTabChange={setDockTab}
        tabs={
          [
            {
              id: 'inspector',
              buttonId: 'btn-dag-open-inspector',
              label: 'Inspector',
              panelTitle: selectedIssue ? `Issue #${selectedIssue.number}` : 'Node Inspector',
              icon: <GitBranch size={13} />,
              count: selectedIssue ? `#${selectedIssue.number}` : null,
              render: () =>
                selectedIssue ? (
                  <div className="cockpit-dock-scroll" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                    <div>
                      <div
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 8,
                          marginBottom: 6,
                        }}
                      >
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                          <span className="mono" style={{ fontWeight: 700 }}>
                            #{selectedIssue.number}
                          </span>
                          <span className={`priority-badge priority-${selectedIssue.priority}`}>
                            {selectedIssue.priority}
                          </span>
                        </div>
                        <span className={`badge badge-${BUCKET_META[selectedIssue.bucket].tone}`}>
                          {BUCKET_META[selectedIssue.bucket].label}
                        </span>
                      </div>

                      <h2
                        style={{
                          margin: 0,
                          fontFamily: 'var(--font-display)',
                          fontSize: 15,
                          lineHeight: 1.35,
                        }}
                      >
                        {selectedIssue.title}
                      </h2>
                    </div>

                    {selectedIssue.reason && (
                      <div
                        className={`issue-reason ${
                          selectedIssue.bucket === 'needs_human'
                            ? 'blocker'
                            : selectedIssue.bucket === 'blocked'
                              ? 'ochre'
                              : ''
                        }`}
                      >
                        <HumanText
                          text={selectedIssue.reason}
                          kind="run_reason"
                          variant="compact"
                          context={`Issue #${selectedIssue.number} (${selectedIssue.bucket})`}
                        />
                      </div>
                    )}

                    {selectedIssue.sub_issues && selectedIssue.sub_issues.length > 0 && (
                      <div>
                        <div className="drawer-section-title">
                          Internal sub-issues (
                          {selectedIssue.sub_issue_progress
                            ? `${selectedIssue.sub_issue_progress.done}/${selectedIssue.sub_issue_progress.total} done`
                            : selectedIssue.sub_issues.length}
                          )
                        </div>
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                          {selectedIssue.sub_issues.map((sub) => (
                            <button
                              key={sub.number}
                              type="button"
                              className="btn btn-sm"
                              style={{ justifyContent: 'space-between', textAlign: 'left' }}
                              onClick={() => onSelectIssue(sub.number)}
                            >
                              <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
                                <strong className="mono">#{sub.number}</strong> {sub.title}
                              </span>
                              <span className={`badge badge-${BUCKET_META[sub.bucket].tone}`}>
                                {BUCKET_META[sub.bucket].shortLabel}
                              </span>
                            </button>
                          ))}
                        </div>
                      </div>
                    )}

                    <div>
                      <div className="drawer-section-title">
                        Depends on ({selectedIssue.depends_on.length})
                      </div>
                      {selectedIssue.depends_on.length === 0 ? (
                        <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                          No dependencies.
                        </div>
                      ) : (
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                          {selectedIssue.depends_on.map((depNum) => {
                            const dep = issuesByNum.get(depNum)
                            const satisfied = !selectedIssue.unmet_dependencies.includes(depNum)
                            return (
                              <button
                                key={depNum}
                                type="button"
                                className="btn btn-sm"
                                style={{ justifyContent: 'space-between', textAlign: 'left' }}
                                onClick={() => setSelectedNum(depNum)}
                              >
                                <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
                                  <strong className="mono">#{depNum}</strong>{' '}
                                  {dep ? dep.title : 'External issue'}
                                </span>
                                <span className={`badge badge-${satisfied ? 'sage' : 'amber'}`}>
                                  {satisfied ? 'Closed' : 'Open'}
                                </span>
                              </button>
                            )
                          })}
                        </div>
                      )}
                    </div>

                    <div>
                      <div className="drawer-section-title">
                        Unblocks ({selectedIssue.dependents.length})
                      </div>
                      {selectedIssue.dependents.length === 0 ? (
                        <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                          No other open issues depend on this one.
                        </div>
                      ) : (
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                          {selectedIssue.dependents.map((childNum) => {
                            const child = issuesByNum.get(childNum)
                            return (
                              <button
                                key={childNum}
                                type="button"
                                className="btn btn-sm"
                                style={{ justifyContent: 'space-between', textAlign: 'left' }}
                                onClick={() => setSelectedNum(childNum)}
                              >
                                <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
                                  <strong className="mono">#{childNum}</strong>{' '}
                                  {child ? child.title : ''}
                                </span>
                                {child && (
                                  <span className={`badge badge-${BUCKET_META[child.bucket].tone}`}>
                                    {BUCKET_META[child.bucket].shortLabel}
                                  </span>
                                )}
                              </button>
                            )
                          })}
                        </div>
                      )}
                    </div>

                    <div
                      style={{
                        display: 'flex',
                        flexDirection: 'column',
                        gap: 8,
                        paddingTop: 10,
                        borderTop: '1px solid var(--border-subtle)',
                      }}
                    >
                      <button
                        type="button"
                        className="btn"
                        onClick={() => onSelectIssue(selectedIssue.number)}
                      >
                        Open issue details
                      </button>

                      {demoMode && selectedIssue.bucket === 'ready_for_merge' && (
                        <button
                          type="button"
                          className="btn btn-emerald"
                          onClick={() => onDemoMergePr(selectedIssue.number)}
                        >
                          <GitMerge size={14} />
                          <span>Simulate merge</span>
                        </button>
                      )}

                      {selectedIssue.state === 'open' &&
                        selectedIssue.bucket !== 'in_progress' &&
                        selectedIssue.bucket !== 'ready_for_merge' &&
                        (selectedIssue.bucket === 'untracked' ||
                        isIssueUnready(selectedIssue.status_label, selectedIssue.labels) ? (
                          <div
                            style={{
                              fontSize: 12,
                              color: 'var(--text-muted)',
                              lineHeight: 1.4,
                            }}
                          >
                            Not ready to run. Open issue details to mark it{' '}
                            <code className="mono">status:ready</code> first.
                          </div>
                        ) : activeRunsByIssue?.[selectedIssue.number] && onOpenRunInMonitor ? (
                          <button
                            type="button"
                            className="btn btn-primary"
                            onClick={() =>
                              onOpenRunInMonitor(activeRunsByIssue[selectedIssue.number])
                            }
                          >
                            <span className="conn-dot running" />
                            <span>Open in Live monitor</span>
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="btn btn-primary"
                            disabled={workerBusy || Boolean(activeRunsByIssue?.[selectedIssue.number])}
                            onClick={() =>
                              onRunIssue(
                                selectedIssue.number,
                                selectedIssue.bucket === 'changes_requested',
                              )
                            }
                          >
                            <Play size={14} />
                            <span>
                              {selectedIssue.bucket === 'changes_requested'
                                ? 'Run rework'
                                : 'Run issue'}
                            </span>
                          </button>
                        ))}
                    </div>
                  </div>
                ) : (
                  <div className="cockpit-dock-empty">
                    Click any issue node in the graph to inspect its dependencies and actions.
                  </div>
                ),
            },
            {
              id: 'blockers',
              buttonId: 'btn-dag-open-blockers',
              label: 'Blockers',
              panelTitle: 'Blocked & Waiting Issues',
              icon: <AlertOctagon size={13} />,
              count: blockerIssues.length,
              alert: blockerIssues.length > 0,
              render: () =>
                blockerIssues.length === 0 ? (
                  <div className="cockpit-dock-empty">
                    No blocked, changes-requested, or dependency-waiting issues right now.
                  </div>
                ) : (
                  <div
                    className="cockpit-dock-scroll"
                    style={{ display: 'flex', flexDirection: 'column', gap: 8 }}
                  >
                    {blockerIssues.map((issue) => {
                      const tone = BUCKET_META[issue.bucket].tone
                      const isSel = selectedNum === issue.number
                      return (
                        <button
                          key={issue.number}
                          type="button"
                          className={`cockpit-blocker-card tone-${tone} ${isSel ? 'is-selected' : ''}`}
                          onClick={() => {
                            setSelectedNum(issue.number)
                            setDockTab('inspector')
                          }}
                        >
                          <div className="cockpit-blocker-head">
                            <span className="mono cockpit-blocker-id">
                              #{issue.number} · {issue.priority}
                            </span>
                            <span className={`badge badge-${tone}`}>
                              {BUCKET_META[issue.bucket].shortLabel}
                            </span>
                          </div>
                          <div className="cockpit-blocker-title">{issue.title}</div>
                          {issue.unmet_dependencies.length > 0 && (
                            <div className="cockpit-blocker-deps">
                              <span>Blocked by</span>
                              {issue.unmet_dependencies.map((dep) => (
                                <span key={dep} className="mono cockpit-blocker-dep-chip">
                                  #{dep}
                                </span>
                              ))}
                            </div>
                          )}
                        </button>
                      )
                    })}
                  </div>
                ),
            },
          ] satisfies EdgeDockTab<DagDockTab>[]
        }
      />
    </section>
  )
})
