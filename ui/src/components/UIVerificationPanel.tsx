import { AlertTriangle, Box, CheckCircle2, Monitor, X, XCircle } from 'lucide-react'
import { useState } from 'react'
import type { UIVerificationReport, UIVerificationScreenshot } from '../types'

export function SandboxBackendBadge({
  backend,
  services,
  title,
}: {
  backend?: string | null
  services?: string[] | null
  title?: string
}) {
  const normalized = (backend || 'worktree').toLowerCase()
  const activeServices = (services || []).filter((s) => Boolean(s && s.trim()))
  const tone =
    normalized === 'docker' ? 'cobalt' : normalized === 'podman' ? 'teal' : 'slate'
  const label =
    activeServices.length > 0 ? `${normalized} + ${activeServices.join(', ')}` : normalized
  const defaultTitle =
    activeServices.length > 0
      ? `Execution sandbox backend: ${normalized} with isolated sidecars (${activeServices.join(', ')})`
      : `Execution sandbox backend: ${normalized}`
  return (
    <span
      className={`badge badge-${tone} mono`}
      title={title || defaultTitle}
      style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}
    >
      <Box size={11} aria-hidden="true" />
      <span>{label}</span>
    </span>
  )
}

interface UIVerificationPanelProps {
  report: UIVerificationReport
  compact?: boolean
}

export function UIVerificationPanel({ report, compact = false }: UIVerificationPanelProps) {
  const [lightboxShot, setLightboxShot] = useState<UIVerificationScreenshot | null>(null)

  const statusToneClass = !report.executed
    ? 'slate'
    : report.passed
      ? 'emerald'
      : 'crimson'
  const statusLabel = !report.executed
    ? 'Skipped'
    : report.passed
      ? 'Passed'
      : 'Failed'

  return (
    <div
      className="ui-verification-panel"
      style={{
        border: '1px solid var(--border-subtle)',
        borderRadius: 'var(--radius-sm)',
        padding: compact ? 10 : 14,
        background: 'var(--bg-subtle)',
        display: 'flex',
        flexDirection: 'column',
        gap: 10,
      }}
    >
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: 8,
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
          <Monitor size={14} color="var(--text-secondary)" aria-hidden="true" />
          <strong style={{ fontSize: 13 }}>UI Verification</strong>
          <span className={`badge badge-${statusToneClass}`}>
            {report.executed ? (
              report.passed ? (
                <CheckCircle2 size={11} aria-hidden="true" />
              ) : (
                <XCircle size={11} aria-hidden="true" />
              )
            ) : null}
            <span>{statusLabel}</span>
          </span>
          <span className="badge badge-slate mono">{report.mode}</span>
          <SandboxBackendBadge backend={report.backend} />
        </div>

        <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
          {report.duration_seconds.toFixed(1)}s
        </span>
      </div>

      {report.summary && (
        <div style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>{report.summary}</div>
      )}

      {!report.executed && report.skipped_reason && (
        <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>{report.skipped_reason}</div>
      )}

      {/* Route / Viewport checks (web mode) */}
      {report.routes_checked.length > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 5 }}>
          <div style={{ fontSize: 11.5, fontWeight: 600, color: 'var(--text-muted)' }}>
            Routes checked ({report.routes_checked.length})
          </div>
          {report.routes_checked.map((r, idx) => (
            <div
              key={`${r.route}-${r.viewport}-${idx}`}
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                gap: 8,
                padding: '6px 8px',
                borderRadius: 'var(--radius-sm)',
                background: 'var(--bg-surface)',
                border: '1px solid var(--border-subtle)',
                fontSize: 12,
                flexWrap: 'wrap',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                <span className={`badge badge-${r.passed ? 'emerald' : 'crimson'}`}>
                  {r.passed ? 'PASS' : 'FAIL'}
                </span>
                <span className="mono" style={{ fontWeight: 600 }}>
                  {r.route}
                </span>
                <span className="mono" style={{ color: 'var(--text-muted)', fontSize: 11 }}>
                  {r.viewport || `${r.width}x${r.height}`}
                </span>
                {r.http_status != null && (
                  <span className="mono" style={{ fontSize: 11, color: 'var(--text-secondary)' }}>
                    HTTP {r.http_status}
                  </span>
                )}
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                {r.broken_images.length > 0 && (
                  <span className="badge badge-amber mono">
                    {r.broken_images.length} broken img
                  </span>
                )}
                {r.has_horizontal_overflow && (
                  <span className="badge badge-amber mono">overflow</span>
                )}
                {r.console_errors.length > 0 && (
                  <span className="badge badge-crimson mono">
                    {r.console_errors.length} console err
                  </span>
                )}
                {r.page_errors.length > 0 && (
                  <span className="badge badge-crimson mono">
                    {r.page_errors.length} page err
                  </span>
                )}
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Console & Page Errors */}
      {(report.console_errors.length > 0 ||
        report.page_errors.length > 0 ||
        report.failures.length > 0) && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          {report.console_errors.length > 0 && (
            <div className="issue-reason blocker">
              <div style={{ display: 'flex', alignItems: 'center', gap: 5, fontWeight: 600, fontSize: 12 }}>
                <AlertTriangle size={12} />
                <span>Console errors ({report.console_errors.length})</span>
              </div>
              <ul style={{ margin: '4px 0 0', paddingLeft: 16, fontSize: 11.5 }} className="mono">
                {report.console_errors.slice(0, 6).map((err, idx) => (
                  <li key={idx}>{err}</li>
                ))}
              </ul>
            </div>
          )}

          {report.page_errors.length > 0 && (
            <div className="issue-reason blocker">
              <div style={{ display: 'flex', alignItems: 'center', gap: 5, fontWeight: 600, fontSize: 12 }}>
                <AlertTriangle size={12} />
                <span>Uncaught page errors ({report.page_errors.length})</span>
              </div>
              <ul style={{ margin: '4px 0 0', paddingLeft: 16, fontSize: 11.5 }} className="mono">
                {report.page_errors.slice(0, 6).map((err, idx) => (
                  <li key={idx}>{err}</li>
                ))}
              </ul>
            </div>
          )}

          {report.failures.length > 0 && (
            <div className="issue-reason blocker">
              <div style={{ fontWeight: 600, fontSize: 12 }}>Failures</div>
              <ul style={{ margin: '4px 0 0', paddingLeft: 16, fontSize: 11.5 }}>
                {report.failures.slice(0, 6).map((f, idx) => (
                  <li key={idx}>{f}</li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}

      {/* Screenshot Thumbnails */}
      {report.screenshots.length > 0 && (
        <div>
          <div style={{ fontSize: 11.5, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 6 }}>
            Screenshots ({report.screenshots.length})
          </div>
          <div
            style={{
              display: 'grid',
              gridTemplateColumns: compact
                ? 'repeat(auto-fill, minmax(120px, 1fr))'
                : 'repeat(auto-fill, minmax(170px, 1fr))',
              gap: 8,
            }}
          >
            {report.screenshots.map((shot) => (
              <button
                key={shot.filename}
                type="button"
                onClick={() => setLightboxShot(shot)}
                style={{
                  border: '1px solid var(--border-subtle)',
                  borderRadius: 'var(--radius-sm)',
                  background: 'var(--bg-surface)',
                  padding: 4,
                  textAlign: 'left',
                  cursor: 'pointer',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 4,
                }}
                title={`View ${shot.label || shot.filename}`}
              >
                {shot.url ? (
                  <img
                    src={shot.url}
                    alt={shot.label || shot.filename}
                    loading="lazy"
                    style={{
                      width: '100%',
                      height: compact ? 84 : 112,
                      objectFit: 'cover',
                      objectPosition: 'top',
                      borderRadius: 3,
                      background: 'var(--bg-subtle)',
                    }}
                  />
                ) : null}
                <span
                  className="mono"
                  style={{
                    fontSize: 11,
                    color: 'var(--text-secondary)',
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                    padding: '0 2px',
                  }}
                >
                  {shot.label || shot.filename}
                </span>
              </button>
            ))}
          </div>
        </div>
      )}

      {/* Lightbox Modal for full-resolution screenshot inspection */}
      {lightboxShot && lightboxShot.url && (
        <div
          className="drawer-backdrop"
          onClick={() => setLightboxShot(null)}
          role="dialog"
          aria-modal="true"
          aria-label={`Screenshot preview: ${lightboxShot.label || lightboxShot.filename}`}
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: 24,
            zIndex: 1200,
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{
              background: 'var(--bg-surface)',
              border: '1px solid var(--border-strong)',
              borderRadius: 'var(--radius-md)',
              maxWidth: '92vw',
              maxHeight: '90vh',
              display: 'flex',
              flexDirection: 'column',
              overflow: 'hidden',
            }}
          >
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                padding: '10px 14px',
                borderBottom: '1px solid var(--border-subtle)',
                gap: 12,
              }}
            >
              <span className="mono" style={{ fontSize: 12.5, fontWeight: 600 }}>
                {lightboxShot.label || lightboxShot.filename}
              </span>
              <button
                type="button"
                className="btn btn-icon btn-ghost"
                onClick={() => setLightboxShot(null)}
                aria-label="Close screenshot preview"
              >
                <X size={16} />
              </button>
            </div>
            <div style={{ overflow: 'auto', padding: 12, background: 'var(--bg-subtle)' }}>
              <img
                src={lightboxShot.url}
                alt={lightboxShot.label || lightboxShot.filename}
                style={{ maxWidth: '100%', height: 'auto', display: 'block' }}
              />
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
