import { X } from 'lucide-react'
import {
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
  useEffect,
  useRef,
  useState,
} from 'react'

export interface EdgeDockTab<T extends string = string> {
  id: T
  buttonId?: string
  label: string
  title?: string
  icon: ReactNode
  count?: number | string | null
  muted?: boolean
  alert?: boolean
  panelTitle?: string
  panelAriaLabel?: string
  headerRight?: ReactNode
  render: () => ReactNode
}

export interface EdgeDockProps<T extends string = string> {
  ariaLabel?: string
  storageKey: string
  defaultWidth?: number
  minWidth?: number
  maxWidth?: number
  tabs: EdgeDockTab<T>[]
  activeTab: T | null
  onActiveTabChange: (next: T | null) => void
  onResizingChange?: (resizing: boolean) => void
  closeOnEscape?: boolean
}

function clampWidth(width: number, minWidth: number, maxWidth: number): number {
  const viewportMax =
    typeof window !== 'undefined'
      ? Math.max(minWidth, Math.min(maxWidth, window.innerWidth - 56))
      : maxWidth
  return Math.max(minWidth, Math.min(viewportMax, Math.round(width)))
}

function readStoredWidth(
  storageKey: string,
  defaultWidth: number,
  minWidth: number,
  maxWidth: number,
): number {
  if (typeof window === 'undefined') return defaultWidth
  try {
    const raw = window.localStorage.getItem(storageKey)
    if (!raw) return clampWidth(defaultWidth, minWidth, maxWidth)
    const parsed = Number.parseInt(raw, 10)
    return Number.isFinite(parsed)
      ? clampWidth(parsed, minWidth, maxWidth)
      : clampWidth(defaultWidth, minWidth, maxWidth)
  } catch {
    return clampWidth(defaultWidth, minWidth, maxWidth)
  }
}

export function EdgeDock<T extends string = string>({
  ariaLabel = 'Side dock panels',
  storageKey,
  defaultWidth = 520,
  minWidth = 320,
  maxWidth = 1100,
  tabs,
  activeTab,
  onActiveTabChange,
  onResizingChange,
  closeOnEscape = true,
}: EdgeDockProps<T>) {
  const [dockWidth, setDockWidth] = useState<number>(() =>
    readStoredWidth(storageKey, defaultWidth, minWidth, maxWidth),
  )
  const [isResizing, setIsResizing] = useState(false)
  const dockWidthRef = useRef(dockWidth)

  useEffect(() => {
    dockWidthRef.current = dockWidth
  }, [dockWidth])

  useEffect(() => {
    onResizingChange?.(isResizing)
  }, [isResizing, onResizingChange])

  useEffect(() => {
    if (!isResizing) return
    const prevUserSelect = document.body.style.userSelect
    const prevCursor = document.body.style.cursor
    document.body.style.userSelect = 'none'
    document.body.style.cursor = 'col-resize'
    return () => {
      document.body.style.userSelect = prevUserSelect
      document.body.style.cursor = prevCursor
    }
  }, [isResizing])

  useEffect(() => {
    const onResize = () => setDockWidth((w) => clampWidth(w, minWidth, maxWidth))
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [minWidth, maxWidth])

  useEffect(() => {
    if (!closeOnEscape || !activeTab) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      e.stopPropagation()
      onActiveTabChange(null)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [closeOnEscape, activeTab, onActiveTabChange])

  const persistWidth = (width: number) => {
    try {
      window.localStorage.setItem(storageKey, String(width))
    } catch {
      // Ignore storage errors in restricted browsing contexts.
    }
  }

  const handleResizeStart = (e: ReactPointerEvent<HTMLDivElement>) => {
    e.preventDefault()
    e.currentTarget.setPointerCapture(e.pointerId)
    setIsResizing(true)
  }

  const handleResizeMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!isResizing) return
    const next = clampWidth(window.innerWidth - e.clientX, minWidth, maxWidth)
    dockWidthRef.current = next
    setDockWidth(next)
  }

  const handleResizeEnd = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!isResizing) return
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId)
    }
    setIsResizing(false)
    persistWidth(dockWidthRef.current)
  }

  const handleResizeReset = () => {
    const next = clampWidth(defaultWidth, minWidth, maxWidth)
    dockWidthRef.current = next
    setDockWidth(next)
    persistWidth(next)
  }

  const currentTab = activeTab ? tabs.find((t) => t.id === activeTab) ?? null : null

  if (tabs.length === 0) return null

  return (
    <aside
      className={`cockpit-edge-dock ${currentTab ? 'is-open' : ''}`}
      aria-label={ariaLabel}
    >
      <div
        className="cockpit-edge-tabs"
        role="tablist"
        aria-label={ariaLabel}
        aria-orientation="vertical"
      >
        {tabs.map((tab) => {
          const isSelected = currentTab?.id === tab.id
          const hasCount =
            tab.count !== undefined && tab.count !== null && tab.count !== '' && tab.count !== 0
          return (
            <button
              key={tab.id}
              id={tab.buttonId}
              type="button"
              role="tab"
              aria-selected={isSelected}
              className={`cockpit-edge-tab ${tab.muted ? 'is-muted-tab' : ''} ${tab.alert ? 'is-alert-tab' : ''} ${isSelected ? 'is-active' : ''}`}
              onClick={() => onActiveTabChange(isSelected ? null : tab.id)}
              title={tab.title ?? `Toggle ${tab.label} panel`}
            >
              <span className="cockpit-edge-tab-icon" aria-hidden="true">
                {tab.icon}
              </span>
              <span className="cockpit-edge-tab-label">{tab.label}</span>
              {hasCount && (
                <span className="cockpit-edge-tab-count mono">{tab.count}</span>
              )}
            </button>
          )
        })}
      </div>

      {currentTab && (
        <div
          className={`cockpit-dock-panel ${isResizing ? 'is-resizing' : ''}`}
          style={{ width: dockWidth }}
          role="tabpanel"
          aria-label={currentTab.panelAriaLabel ?? currentTab.panelTitle ?? currentTab.label}
        >
          <div
            className={`cockpit-dock-resizer ${isResizing ? 'is-dragging' : ''}`}
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize side panel width"
            aria-valuenow={dockWidth}
            aria-valuemin={minWidth}
            aria-valuemax={maxWidth}
            tabIndex={0}
            title="Drag to resize · Double-click to reset width"
            onPointerDown={handleResizeStart}
            onPointerMove={handleResizeMove}
            onPointerUp={handleResizeEnd}
            onPointerCancel={handleResizeEnd}
            onDoubleClick={handleResizeReset}
            onKeyDown={(e) => {
              if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
                e.preventDefault()
                const delta = e.key === 'ArrowLeft' ? 32 : -32
                const next = clampWidth(dockWidth + delta, minWidth, maxWidth)
                dockWidthRef.current = next
                setDockWidth(next)
                persistWidth(next)
              }
            }}
          >
            <span className="cockpit-dock-resizer-grip" aria-hidden="true" />
          </div>

          <div className="cockpit-dock-header">
            <div className="cockpit-dock-title-group">
              <span className="cockpit-dock-title-icon" aria-hidden="true">
                {currentTab.icon}
              </span>
              <strong>{currentTab.panelTitle ?? currentTab.label}</strong>
              {currentTab.count !== undefined &&
                currentTab.count !== null &&
                currentTab.count !== '' && (
                  <span className="tab-count">{currentTab.count}</span>
                )}
            </div>

            <div className="cockpit-dock-actions">
              {isResizing && (
                <span className="mono cockpit-dock-width-readout">{dockWidth}px</span>
              )}
              {currentTab.headerRight}
              <button
                type="button"
                className="btn btn-sm btn-icon btn-ghost"
                onClick={() => onActiveTabChange(null)}
                aria-label="Collapse side panel"
                title="Collapse panel (Esc)"
              >
                <X size={15} />
              </button>
            </div>
          </div>

          <div className="cockpit-dock-body">{currentTab.render()}</div>
        </div>
      )}
    </aside>
  )
}
