import {
  AlertTriangle,
  Bell,
  BellOff,
  Check,
  CheckCheck,
  ExternalLink,
  Loader2,
  Plus,
  Send,
  Settings2,
  Smartphone,
  Trash2,
  Webhook,
  X,
} from 'lucide-react'
import { useEffect, useState } from 'react'
import {
  getAndroidNotificationStatus,
  isAndroidApp,
  openAndroidServerSettings,
  requestAndroidNotificationPermission,
} from '../androidBridge'
import { api } from '../api'
import { formatRelativeTime } from '../format'
import type {
  NotificationDeliveryResult,
  NotificationItem,
  NotificationSettings,
} from '../types'
import { HumanText } from './HumanText'

interface NotificationsModalProps {
  notifications: NotificationItem[]
  unreadCount: number
  settings: NotificationSettings | null
  activeRepo: string
  browserNotificationsEnabled: boolean
  onToggleBrowserNotifications: (enabled: boolean) => Promise<void>
  onClose: () => void
  onInspectIssue: (issueNumber: number, targetRepo?: string | null, notificationId?: number) => void
  onAckNotification: (notificationId: number) => Promise<void>
  onAckAll: () => Promise<void>
  onSettingsUpdated: (updated: NotificationSettings) => void
  onRefreshNotifications: () => Promise<void>
}

interface EditableWebhook {
  name: string
  enabled: boolean
  format: 'generic' | 'slack' | 'discord'
  url: string
  has_url: boolean
  url_preview?: string
}

export function NotificationsModal({
  notifications,
  unreadCount,
  settings,
  activeRepo,
  browserNotificationsEnabled,
  onToggleBrowserNotifications,
  onClose,
  onInspectIssue,
  onAckNotification,
  onAckAll,
  onSettingsUpdated,
  onRefreshNotifications,
}: NotificationsModalProps) {
  const [tab, setTab] = useState<'inbox' | 'settings'>('inbox')
  const [filterUnread, setFilterUnread] = useState(false)
  const [busy, setBusy] = useState(false)
  const [testing, setTesting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [testResults, setTestResults] = useState<NotificationDeliveryResult[] | null>(null)

  const inAndroid = isAndroidApp()
  const [androidStatus, setAndroidStatus] = useState(() => getAndroidNotificationStatus())
  const browserSupported = typeof window !== 'undefined' && 'Notification' in window
  const [browserPermission, setBrowserPermission] = useState<NotificationPermission | 'unsupported'>(
    () => (browserSupported ? Notification.permission : 'unsupported'),
  )

  // Settings form state
  const [enabled, setEnabled] = useState(settings?.enabled ?? true)
  const [dashboardUrl, setDashboardUrl] = useState(settings?.dashboard_url ?? '')
  const [evNeedsHuman, setEvNeedsHuman] = useState(settings?.events.needs_human ?? true)
  const [evRunError, setEvRunError] = useState(settings?.events.run_error ?? true)
  const [evBlocked, setEvBlocked] = useState(settings?.events.blocked ?? false)

  const [ntfyEnabled, setNtfyEnabled] = useState(settings?.ntfy.enabled ?? false)
  const [ntfyServerUrl, setNtfyServerUrl] = useState(
    settings?.ntfy.server_url || 'https://ntfy.sh',
  )
  const [ntfyTopic, setNtfyTopic] = useState(settings?.ntfy.topic ?? '')
  const [ntfyPriority, setNtfyPriority] = useState<
    'min' | 'low' | 'default' | 'high' | 'urgent'
  >(settings?.ntfy.priority ?? 'high')
  const [ntfyToken, setNtfyToken] = useState('')
  const [ntfyHasToken, setNtfyHasToken] = useState(settings?.ntfy.has_token ?? false)
  const [ntfyClearToken, setNtfyClearToken] = useState(false)

  const [poEnabled, setPoEnabled] = useState(settings?.pushover.enabled ?? false)
  const [poUserKey, setPoUserKey] = useState('')
  const [poApiToken, setPoApiToken] = useState('')
  const [poHasUserKey, setPoHasUserKey] = useState(settings?.pushover.has_user_key ?? false)
  const [poHasApiToken, setPoHasApiToken] = useState(settings?.pushover.has_api_token ?? false)
  const [poPriority, setPoPriority] = useState(settings?.pushover.priority ?? 1)
  const [poSound, setPoSound] = useState(settings?.pushover.sound ?? '')

  const [webhooks, setWebhooks] = useState<EditableWebhook[]>(() =>
    (settings?.webhooks ?? []).map((w) => ({
      name: w.name,
      enabled: w.enabled,
      format: w.format,
      url: '',
      has_url: w.has_url,
      url_preview: w.url_preview,
    })),
  )

  useEffect(() => {
    if (!settings) return
    setEnabled(settings.enabled)
    setDashboardUrl(settings.dashboard_url || '')
    setEvNeedsHuman(settings.events.needs_human)
    setEvRunError(settings.events.run_error)
    setEvBlocked(settings.events.blocked)
    setNtfyEnabled(settings.ntfy.enabled)
    setNtfyServerUrl(settings.ntfy.server_url || 'https://ntfy.sh')
    setNtfyTopic(settings.ntfy.topic || '')
    setNtfyPriority(settings.ntfy.priority || 'high')
    setNtfyHasToken(settings.ntfy.has_token)
    setPoEnabled(settings.pushover.enabled)
    setPoHasUserKey(settings.pushover.has_user_key)
    setPoHasApiToken(settings.pushover.has_api_token)
    setPoPriority(settings.pushover.priority)
    setPoSound(settings.pushover.sound || '')
    setWebhooks(
      (settings.webhooks ?? []).map((w) => ({
        name: w.name,
        enabled: w.enabled,
        format: w.format,
        url: '',
        has_url: w.has_url,
        url_preview: w.url_preview,
      })),
    )
  }, [settings])

  const visibleNotifications = filterUnread
    ? notifications.filter((n) => !n.acknowledged)
    : notifications

  const handleSaveSettings = async (e: React.FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const payload: Record<string, unknown> = {
        enabled,
        dashboard_url: dashboardUrl.trim(),
        events: {
          needs_human: evNeedsHuman,
          run_error: evRunError,
          blocked: evBlocked,
        },
        ntfy: {
          enabled: ntfyEnabled,
          server_url: ntfyServerUrl.trim() || 'https://ntfy.sh',
          topic: ntfyTopic.trim(),
          priority: ntfyPriority,
          ...(ntfyClearToken
            ? { clear_token: true }
            : ntfyToken.trim()
              ? { token: ntfyToken.trim() }
              : {}),
        },
        pushover: {
          enabled: poEnabled,
          priority: poPriority,
          sound: poSound.trim(),
          ...(poUserKey.trim() ? { user_key: poUserKey.trim() } : {}),
          ...(poApiToken.trim() ? { api_token: poApiToken.trim() } : {}),
        },
        webhooks: webhooks
          .filter((w) => w.name.trim() || w.url.trim() || w.has_url)
          .map((w, idx) => ({
            name: w.name.trim() || `webhook-${idx + 1}`,
            enabled: w.enabled,
            format: w.format,
            ...(w.url.trim() ? { url: w.url.trim() } : {}),
          })),
      }

      const updated = await api.updateNotificationSettings(payload)
      onSettingsUpdated(updated)
      setNtfyToken('')
      setNtfyClearToken(false)
      setPoUserKey('')
      setPoApiToken('')
      setNotice('Notification settings saved.')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save notification settings')
    } finally {
      setBusy(false)
    }
  }

  const handleSendTest = async () => {
    setTesting(true)
    setError(null)
    setNotice(null)
    setTestResults(null)
    try {
      const res = await api.sendTestNotification()
      setTestResults(res.delivery_results)
      await onRefreshNotifications()
      const okCount = res.delivery_results.filter((r) => r.ok).length
      const failCount = res.delivery_results.length - okCount
      if (res.delivery_results.length === 0) {
        setNotice(
          'Test alert sent to this dashboard. Configure ntfy, Pushover, or a webhook below for mobile push alerts.',
        )
      } else if (failCount === 0) {
        setNotice(
          `Test alert sent to ${okCount} ${okCount === 1 ? 'channel' : 'channels'}.`,
        )
      } else {
        setError(
          `Sent to ${okCount} ${okCount === 1 ? 'channel' : 'channels'}, ${failCount} failed. See details below.`,
        )
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to send test alert')
    } finally {
      setTesting(false)
    }
  }

  const handleBrowserToggle = async () => {
    setError(null)
    try {
      await onToggleBrowserNotifications(!browserNotificationsEnabled)
      if (browserSupported) {
        setBrowserPermission(Notification.permission)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not update browser notification permission')
    }
  }

  const addWebhookRow = () => {
    setWebhooks((prev) => [
      ...prev,
      {
        name: `webhook-${prev.length + 1}`,
        enabled: true,
        format: 'discord',
        url: '',
        has_url: false,
      },
    ])
  }

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="notifications-modal-title"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className="modal-panel notif-modal-panel">
        <div className="modal-header">
          <div style={{ minWidth: 0 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <Bell size={17} />
              <h2 id="notifications-modal-title" className="panel-title">
                Alerts
              </h2>
              {unreadCount > 0 && <span className="badge badge-crimson">{unreadCount} unread</span>}
            </div>
            <p className="modal-subtitle">
              Get notified in your browser, Android app, or push channels when a run needs attention.
            </p>
          </div>
          <button
            id="btn-close-alerts-header"
            type="button"
            className="btn btn-sm modal-close-btn"
            onClick={onClose}
            aria-label="Close alerts"
            title="Close (Esc)"
          >
            <X size={15} />
            <span>Close</span>
          </button>
        </div>

        <div className="inspector-tabs" role="tablist">
          <button
            id="tab-notif-inbox"
            type="button"
            role="tab"
            aria-selected={tab === 'inbox'}
            className={`inspector-tab ${tab === 'inbox' ? 'active' : ''}`}
            onClick={() => setTab('inbox')}
          >
            <Bell size={13} />
            <span>Inbox ({notifications.length})</span>
          </button>
          <button
            id="tab-notif-settings"
            type="button"
            role="tab"
            aria-selected={tab === 'settings'}
            className={`inspector-tab ${tab === 'settings' ? 'active' : ''}`}
            onClick={() => {
              setTab('settings')
              if (inAndroid) setAndroidStatus(getAndroidNotificationStatus())
            }}
          >
            <Settings2 size={13} />
            <span>Channels</span>
          </button>
        </div>

        <div className="modal-body">
          {error && (
            <div className="alert-banner error" role="alert" style={{ marginBottom: 12 }}>
              <span>{error}</span>
            </div>
          )}
          {notice && (
            <div className="alert-banner info" role="status" style={{ marginBottom: 12 }}>
              <span>{notice}</span>
            </div>
          )}
          {testResults && testResults.length > 0 && (
            <div className="notif-delivery-list" style={{ marginBottom: 12 }}>
              {testResults.map((res, idx) => (
                <div key={`${res.channel}-${idx}`} className="notif-delivery-row">
                  <span className="mono">{res.channel}</span>
                  <span className={`badge ${res.ok ? 'badge-emerald' : 'badge-crimson'}`}>
                    {res.ok ? `OK (${res.status_code ?? 200})` : 'Failed'}
                  </span>
                  {res.error && (
                    <span className="mono" style={{ fontSize: 11.5, color: 'var(--crimson)' }}>
                      {res.error}
                    </span>
                  )}
                </div>
              ))}
            </div>
          )}

          {tab === 'inbox' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
              <div className="notif-toolbar">
                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    className={`btn btn-sm ${!filterUnread ? 'btn-primary' : ''}`}
                    onClick={() => setFilterUnread(false)}
                  >
                    All ({notifications.length})
                  </button>
                  <button
                    type="button"
                    className={`btn btn-sm ${filterUnread ? 'btn-primary' : ''}`}
                    onClick={() => setFilterUnread(true)}
                  >
                    Unread ({unreadCount})
                  </button>
                </div>

                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                  <button
                    id="btn-send-test-alert-inbox"
                    type="button"
                    className="btn btn-sm"
                    disabled={testing}
                    onClick={() => void handleSendTest()}
                  >
                    {testing ? <Loader2 size={13} className="spin" /> : <Send size={13} />}
                    <span>Test alert</span>
                  </button>
                  {unreadCount > 0 && (
                    <button
                      id="btn-ack-all-alerts"
                      type="button"
                      className="btn btn-sm"
                      onClick={() => void onAckAll()}
                    >
                      <CheckCheck size={13} />
                      <span>Mark all read</span>
                    </button>
                  )}
                </div>
              </div>

              {visibleNotifications.length === 0 ? (
                <div className="col-empty" style={{ padding: '28px 16px' }}>
                  <BellOff size={20} style={{ marginBottom: 8, opacity: 0.6 }} />
                  <div>
                    {filterUnread
                      ? 'All alerts have been read.'
                      : 'No alerts yet. Alerts appear here when an issue needs human review.'}
                  </div>
                </div>
              ) : (
                <div className="notif-list">
                  {visibleNotifications.map((item) => {
                    const isUrgent = item.severity === 'urgent' || item.kind === 'needs_human'
                    return (
                      <div
                        key={item.id}
                        className={`notif-card ${item.acknowledged ? 'is-read' : 'is-unread'} ${
                          isUrgent ? 'is-urgent' : ''
                        }`}
                      >
                        <div className="notif-card-top">
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                            <span
                              className={`badge ${
                                item.kind === 'needs_human' || item.kind === 'run_error'
                                  ? 'badge-crimson'
                                  : item.kind === 'blocked' ||
                                      item.kind === 'sandbox_fix_pr' ||
                                      item.kind === 'system_audit'
                                    ? 'badge-amber'
                                    : 'badge-teal'
                              }`}
                            >
                              {item.kind === 'needs_human'
                                ? 'Needs human'
                                : item.kind === 'run_error'
                                  ? 'Run error'
                                  : item.kind === 'blocked'
                                    ? 'Blocked'
                                    : item.kind === 'sandbox_fix_pr'
                                      ? 'Sandbox PR'
                                      : item.kind === 'system_audit'
                                        ? 'System audit'
                                        : 'Test alert'}
                            </span>
                            {item.target_repo && (
                              <span className="badge badge-slate mono">{item.target_repo}</span>
                            )}
                            {item.issue_number !== null && (
                              <span className="mono" style={{ fontSize: 12, fontWeight: 700 }}>
                                #{item.issue_number}
                              </span>
                            )}
                          </div>
                          <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                            {formatRelativeTime(item.created_at)}
                          </span>
                        </div>

                        <div className="notif-card-title">{item.title}</div>
                        <div className="notif-card-message">
                          <HumanText
                            text={item.message}
                            kind="notification"
                            variant="compact"
                            context={item.title}
                          />
                        </div>

                        {item.delivery_results && item.delivery_results.length > 0 && (
                          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 6 }}>
                            {item.delivery_results.map((dr, idx) => (
                              <span
                                key={`${item.id}-${dr.channel}-${idx}`}
                                className={`badge mono ${dr.ok ? 'badge-emerald' : 'badge-crimson'}`}
                              >
                                {dr.channel}: {dr.ok ? 'sent' : 'failed'}
                              </span>
                            ))}
                          </div>
                        )}

                        <div className="notif-card-actions">
                          {item.issue_number !== null && (
                            <button
                              type="button"
                              className="btn btn-sm btn-primary"
                              onClick={() => {
                                onInspectIssue(item.issue_number!, item.target_repo, item.id)
                              }}
                            >
                              <AlertTriangle size={13} />
                              <span>
                                View #{item.issue_number}
                                {item.target_repo &&
                                item.target_repo.toLowerCase() !== activeRepo.toLowerCase()
                                  ? ` (${item.target_repo.split('/').pop()})`
                                  : ''}
                              </span>
                            </button>
                          )}
                          {item.issue_url && (
                            <a
                              href={item.issue_url}
                              target="_blank"
                              rel="noreferrer"
                              className="btn btn-sm"
                            >
                              <ExternalLink size={12} />
                              <span>GitHub</span>
                            </a>
                          )}
                          {!item.acknowledged && (
                            <button
                              type="button"
                              className="btn btn-sm btn-ghost"
                              onClick={() => void onAckNotification(item.id)}
                            >
                              <Check size={13} />
                              <span>Mark read</span>
                            </button>
                          )}
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          )}

          {tab === 'settings' && (
            <form
              id="notif-settings-form"
              onSubmit={(e) => void handleSaveSettings(e)}
              style={{ display: 'flex', flexDirection: 'column', gap: 16 }}
            >
              {/* On-Device Mobile / Browser Notifications */}
              <div className="notif-section">
                <div className="notif-section-head">
                  <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                    <Smartphone size={15} />
                    <strong>Device alerts</strong>
                  </div>
                </div>

                {inAndroid ? (
                  <div className="notif-device-box">
                    <div style={{ fontSize: 13 }}>
                      Connected to the <strong>VibeFab Android app</strong>. Native
                      notifications and background checks are built in.
                    </div>
                    <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginTop: 8 }}>
                      <span
                        className={`badge ${
                          androidStatus?.enabled && androidStatus?.permissionGranted
                            ? 'badge-emerald'
                            : 'badge-amber'
                        }`}
                      >
                        {androidStatus?.permissionGranted
                          ? androidStatus.enabled
                            ? 'Alerts active'
                            : 'Disabled in app settings'
                          : 'Permission needed'}
                      </span>
                      {androidStatus?.backgroundPolling && (
                        <span className="badge badge-teal">Background polling on</span>
                      )}
                    </div>
                    <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginTop: 10 }}>
                      {!androidStatus?.permissionGranted && (
                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          onClick={() => {
                            requestAndroidNotificationPermission()
                            setTimeout(() => setAndroidStatus(getAndroidNotificationStatus()), 800)
                          }}
                        >
                          Allow notifications
                        </button>
                      )}
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={openAndroidServerSettings}
                      >
                        Open Android settings
                      </button>
                    </div>
                  </div>
                ) : (
                  <div className="notif-device-box">
                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        gap: 12,
                        flexWrap: 'wrap',
                      }}
                    >
                      <div style={{ fontSize: 13 }}>
                        <strong>Browser notifications</strong>
                        <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 2 }}>
                          {!browserSupported
                            ? 'Not supported in this browser.'
                            : browserPermission === 'denied'
                              ? 'Blocked in browser settings. Allow notifications for this site to receive alerts.'
                              : browserNotificationsEnabled && browserPermission === 'granted'
                                ? 'Enabled. Browser alerts appear when an issue needs attention.'
                                : 'Show browser notifications when alerts arrive.'}
                        </div>
                      </div>
                      <button
                        id="btn-toggle-browser-notifs"
                        type="button"
                        className={`btn btn-sm ${
                          browserNotificationsEnabled && browserPermission === 'granted'
                            ? ''
                            : 'btn-primary'
                        }`}
                        disabled={!browserSupported || browserPermission === 'denied'}
                        onClick={() => void handleBrowserToggle()}
                      >
                        {browserNotificationsEnabled && browserPermission === 'granted'
                          ? 'Turn off'
                          : 'Turn on'}
                      </button>
                    </div>
                  </div>
                )}
              </div>

              {/* Event Triggers & Deep Link */}
              <div className="notif-section">
                <div className="notif-section-head">
                  <strong>Triggers</strong>
                  <label className="notif-toggle-label">
                    <input
                      type="checkbox"
                      checked={enabled}
                      onChange={(e) => setEnabled(e.target.checked)}
                    />
                    <span>Enable alerts</span>
                  </label>
                </div>

                <div className="notif-checkbox-grid">
                  <label className="notif-toggle-label">
                    <input
                      type="checkbox"
                      checked={evNeedsHuman}
                      onChange={(e) => setEvNeedsHuman(e.target.checked)}
                    />
                    <span>
                      Needs human (<code className="mono">status:needs-human</code>)
                    </span>
                  </label>
                  <label className="notif-toggle-label">
                    <input
                      type="checkbox"
                      checked={evRunError}
                      onChange={(e) => setEvRunError(e.target.checked)}
                    />
                    <span>Run error</span>
                  </label>
                  <label className="notif-toggle-label">
                    <input
                      type="checkbox"
                      checked={evBlocked}
                      onChange={(e) => setEvBlocked(e.target.checked)}
                    />
                    <span>
                      Blocked issues (<code className="mono">status:blocked</code>)
                    </span>
                  </label>
                </div>

                <div className="notif-field" style={{ marginTop: 10 }}>
                  <label htmlFor="notif-dashboard-url">
                    Dashboard URL (optional, opened when tapping mobile push alerts)
                  </label>
                  <input
                    id="notif-dashboard-url"
                    type="url"
                    className="input mono"
                    placeholder="http://192.168.1.50:8420 or https://factory.tailnet.ts.net"
                    value={dashboardUrl}
                    onChange={(e) => setDashboardUrl(e.target.value)}
                  />
                </div>
              </div>

              {/* ntfy Mobile Push */}
              <div className="notif-section">
                <div className="notif-section-head">
                  <div>
                    <strong>ntfy push (iOS and Android)</strong>
                    <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 2 }}>
                      Install the free <code>ntfy</code> app on your phone and subscribe to a
                      private topic for lock-screen alerts.
                    </div>
                  </div>
                  <label className="notif-toggle-label">
                    <input
                      id="toggle-ntfy-enabled"
                      type="checkbox"
                      checked={ntfyEnabled}
                      onChange={(e) => setNtfyEnabled(e.target.checked)}
                    />
                    <span>Enabled</span>
                  </label>
                </div>

                <div className="notif-field-grid">
                  <div className="notif-field">
                    <label htmlFor="notif-ntfy-topic">Topic</label>
                    <input
                      id="notif-ntfy-topic"
                      type="text"
                      className="input mono"
                      placeholder="my-secret-factory-alerts"
                      value={ntfyTopic}
                      onChange={(e) => setNtfyTopic(e.target.value)}
                    />
                  </div>
                  <div className="notif-field">
                    <label htmlFor="notif-ntfy-server">Server URL</label>
                    <input
                      id="notif-ntfy-server"
                      type="url"
                      className="input mono"
                      placeholder="https://ntfy.sh"
                      value={ntfyServerUrl}
                      onChange={(e) => setNtfyServerUrl(e.target.value)}
                    />
                  </div>
                  <div className="notif-field">
                    <label htmlFor="notif-ntfy-priority">Priority</label>
                    <select
                      id="notif-ntfy-priority"
                      className="select"
                      value={ntfyPriority}
                      onChange={(e) =>
                        setNtfyPriority(
                          e.target.value as 'min' | 'low' | 'default' | 'high' | 'urgent',
                        )
                      }
                    >
                      <option value="urgent">Urgent (alarm)</option>
                      <option value="high">High (default)</option>
                      <option value="default">Normal</option>
                      <option value="low">Low</option>
                      <option value="min">Min (silent)</option>
                    </select>
                  </div>
                  <div className="notif-field">
                    <label htmlFor="notif-ntfy-token">
                      Access token (optional{ntfyHasToken ? ' · saved' : ''})
                    </label>
                    <input
                      id="notif-ntfy-token"
                      type="password"
                      className="input mono"
                      placeholder={ntfyHasToken ? '•••••••• (leave blank to keep)' : 'tk_...'}
                      value={ntfyToken}
                      onChange={(e) => {
                        setNtfyToken(e.target.value)
                        setNtfyClearToken(false)
                      }}
                    />
                  </div>
                </div>
              </div>

              {/* Pushover */}
              <div className="notif-section">
                <div className="notif-section-head">
                  <strong>Pushover (iOS and Android)</strong>
                  <label className="notif-toggle-label">
                    <input
                      type="checkbox"
                      checked={poEnabled}
                      onChange={(e) => setPoEnabled(e.target.checked)}
                    />
                    <span>Enabled</span>
                  </label>
                </div>

                {poEnabled && (
                  <div className="notif-field-grid">
                    <div className="notif-field">
                      <label htmlFor="notif-po-user">
                        User key {poHasUserKey ? '(saved)' : ''}
                      </label>
                      <input
                        id="notif-po-user"
                        type="password"
                        className="input mono"
                        placeholder={poHasUserKey ? '•••••••• (keep existing)' : 'uQiRzpo4DXghDmr9QzzfQu27cmVRsG'}
                        value={poUserKey}
                        onChange={(e) => setPoUserKey(e.target.value)}
                      />
                    </div>
                    <div className="notif-field">
                      <label htmlFor="notif-po-token">
                        API token {poHasApiToken ? '(saved)' : ''}
                      </label>
                      <input
                        id="notif-po-token"
                        type="password"
                        className="input mono"
                        placeholder={poHasApiToken ? '•••••••• (keep existing)' : 'azGDORePK8gMaC0QOYAMyEEuzJnyUi'}
                        value={poApiToken}
                        onChange={(e) => setPoApiToken(e.target.value)}
                      />
                    </div>
                    <div className="notif-field">
                      <label htmlFor="notif-po-priority">Priority</label>
                      <select
                        id="notif-po-priority"
                        className="select"
                        value={poPriority}
                        onChange={(e) => setPoPriority(Number(e.target.value))}
                      >
                        <option value={2}>Emergency (repeats until acknowledged)</option>
                        <option value={1}>High (bypasses quiet hours)</option>
                        <option value={0}>Normal</option>
                        <option value={-1}>Low (quiet)</option>
                      </select>
                    </div>
                    <div className="notif-field">
                      <label htmlFor="notif-po-sound">Sound (optional)</label>
                      <input
                        id="notif-po-sound"
                        type="text"
                        className="input mono"
                        placeholder="siren, pushover, bike..."
                        value={poSound}
                        onChange={(e) => setPoSound(e.target.value)}
                      />
                    </div>
                  </div>
                )}
              </div>

              {/* Webhooks (Discord / Slack / Custom) */}
              <div className="notif-section">
                <div className="notif-section-head">
                  <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                    <Webhook size={15} />
                    <strong>Webhooks (Discord, Slack, JSON)</strong>
                  </div>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={addWebhookRow}
                  >
                    <Plus size={13} />
                    <span>Add webhook</span>
                  </button>
                </div>

                {webhooks.length === 0 ? (
                  <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                    No webhooks configured. Add a Discord, Slack, or custom webhook URL.
                  </div>
                ) : (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                    {webhooks.map((wh, idx) => (
                      <div key={idx} className="notif-webhook-row">
                        <input
                          type="text"
                          className="input mono"
                          placeholder="discord"
                          value={wh.name}
                          onChange={(e) =>
                            setWebhooks((prev) =>
                              prev.map((row, i) =>
                                i === idx ? { ...row, name: e.target.value } : row,
                              ),
                            )
                          }
                        />
                        <select
                          className="select"
                          value={wh.format}
                          onChange={(e) =>
                            setWebhooks((prev) =>
                              prev.map((row, i) =>
                                i === idx
                                  ? {
                                      ...row,
                                      format: e.target.value as 'generic' | 'slack' | 'discord',
                                    }
                                  : row,
                              ),
                            )
                          }
                        >
                          <option value="discord">Discord</option>
                          <option value="slack">Slack</option>
                          <option value="generic">Generic JSON</option>
                        </select>
                        <input
                          type="url"
                          className="input mono"
                          placeholder={
                            wh.has_url
                              ? `${wh.url_preview || 'Saved URL'} (blank to keep)`
                              : 'https://discord.com/api/webhooks/...'
                          }
                          value={wh.url}
                          onChange={(e) =>
                            setWebhooks((prev) =>
                              prev.map((row, i) =>
                                i === idx ? { ...row, url: e.target.value } : row,
                              ),
                            )
                          }
                        />
                        <button
                          type="button"
                          className="btn btn-icon btn-ghost"
                          aria-label="Remove webhook"
                          onClick={() =>
                            setWebhooks((prev) => prev.filter((_, i) => i !== idx))
                          }
                        >
                          <Trash2 size={14} />
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>

            </form>
          )}
        </div>

        <div className="modal-footer">
          {tab === 'inbox' ? (
            <>
              <span className="modal-footer-hint">Press Esc or click outside to close</span>
              <div className="modal-footer-actions">
                <button
                  id="btn-close-alerts-footer"
                  type="button"
                  className="btn"
                  onClick={onClose}
                >
                  Close
                </button>
              </div>
            </>
          ) : (
            <>
              <button
                id="btn-send-test-alert-settings"
                type="button"
                className="btn"
                disabled={testing || busy}
                onClick={() => void handleSendTest()}
              >
                {testing ? <Loader2 size={14} className="spin" /> : <Send size={14} />}
                <span>Send test alert</span>
              </button>
              <div className="modal-footer-actions">
                <button
                  id="btn-close-alerts-footer"
                  type="button"
                  className="btn"
                  onClick={onClose}
                >
                  Close
                </button>
                <button
                  id="btn-save-notif-settings"
                  type="submit"
                  form="notif-settings-form"
                  className="btn btn-primary"
                  disabled={busy}
                >
                  {busy ? <Loader2 size={14} className="spin" /> : <Check size={14} />}
                  <span>Save settings</span>
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  )
}
