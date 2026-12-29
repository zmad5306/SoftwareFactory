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
      setNotice('Notification channels and preferences saved.')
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
          'Test alert dispatched to in-app / mobile WebView & browser stream. Configure ntfy, Pushover, or a webhook below for off-LAN push alerts.',
        )
      } else if (failCount === 0) {
        setNotice(`Test alert delivered to ${okCount} external push channel(s).`)
      } else {
        setError(`Delivered to ${okCount} channel(s), but ${failCount} failed. See details below.`)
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
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <Bell size={17} />
              <h2 id="notifications-modal-title" className="panel-title">
                Human-Needed Alerts
              </h2>
              {unreadCount > 0 && <span className="badge badge-crimson">{unreadCount} unread</span>}
            </div>
            <p className="modal-subtitle">
              Instant alerts on mobile, desktop browser, and push channels when SoftwareFactory needs a human.
            </p>
          </div>
          <button
            type="button"
            className="btn btn-icon btn-ghost"
            onClick={onClose}
            aria-label="Close notifications modal"
          >
            <X size={16} />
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
            <span>Alerts Inbox ({notifications.length})</span>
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
            <span>Mobile &amp; Push Channels</span>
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
                    <span>Test Alert</span>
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
                      ? 'All human-needed alerts have been acknowledged.'
                      : 'No alerts yet. You will be notified here and on mobile whenever an issue needs a human.'}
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
                                  : item.kind === 'blocked'
                                    ? 'badge-amber'
                                    : 'badge-teal'
                              }`}
                            >
                              {item.kind === 'needs_human'
                                ? 'Needs Human'
                                : item.kind === 'run_error'
                                  ? 'Worker Error'
                                  : item.kind === 'blocked'
                                    ? 'Blocked'
                                    : 'Test Alert'}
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
                        <div className="notif-card-message">{item.message}</div>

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
                                onClose()
                              }}
                            >
                              <AlertTriangle size={13} />
                              <span>
                                Inspect #{item.issue_number}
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
              onSubmit={(e) => void handleSaveSettings(e)}
              style={{ display: 'flex', flexDirection: 'column', gap: 16 }}
            >
              {/* On-Device Mobile / Browser Notifications */}
              <div className="notif-section">
                <div className="notif-section-head">
                  <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                    <Smartphone size={15} />
                    <strong>On-Device Mobile &amp; Browser Alerts</strong>
                  </div>
                </div>

                {inAndroid ? (
                  <div className="notif-device-box">
                    <div style={{ fontSize: 13 }}>
                      Running inside <strong>SoftwareFactory Android App</strong>. Native heads-up
                      notifications and periodic background checks are built in.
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
                            ? 'Native Alerts Active'
                            : 'Disabled in App Settings'
                          : 'Notification Permission Needed'}
                      </span>
                      {androidStatus?.backgroundPolling && (
                        <span className="badge badge-teal">Background Polling On</span>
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
                          Grant Notification Permission
                        </button>
                      )}
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={openAndroidServerSettings}
                      >
                        Open Android Alert Settings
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
                        <strong>Browser Notifications</strong>
                        <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 2 }}>
                          {!browserSupported
                            ? 'This browser does not support Web Notifications.'
                            : browserPermission === 'denied'
                              ? 'Blocked in browser site settings. Re-enable notifications for this origin to receive OS popups.'
                              : browserNotificationsEnabled && browserPermission === 'granted'
                                ? 'Enabled — OS popups will fire when a run needs a human.'
                                : 'Get desktop/mobile browser popups whenever an alert arrives.'}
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
                          ? 'Disable Browser Popups'
                          : 'Enable Browser Popups'}
                      </button>
                    </div>
                  </div>
                )}
              </div>

              {/* Event Triggers & Deep Link */}
              <div className="notif-section">
                <div className="notif-section-head">
                  <strong>Triggers &amp; Deep Links</strong>
                  <label className="notif-toggle-label">
                    <input
                      type="checkbox"
                      checked={enabled}
                      onChange={(e) => setEnabled(e.target.checked)}
                    />
                    <span>Master enabled</span>
                  </label>
                </div>

                <div className="notif-checkbox-grid">
                  <label className="notif-toggle-label">
                    <input
                      type="checkbox"
                      checked={evNeedsHuman}
                      onChange={(e) => setEvNeedsHuman(e.target.checked)}
                    />
                    <span>Needs Human (`status:needs-human`)</span>
                  </label>
                  <label className="notif-toggle-label">
                    <input
                      type="checkbox"
                      checked={evRunError}
                      onChange={(e) => setEvRunError(e.target.checked)}
                    />
                    <span>Worker / Pipeline Crash</span>
                  </label>
                  <label className="notif-toggle-label">
                    <input
                      type="checkbox"
                      checked={evBlocked}
                      onChange={(e) => setEvBlocked(e.target.checked)}
                    />
                    <span>Blocked Issues (`status:blocked`)</span>
                  </label>
                </div>

                <div className="notif-field" style={{ marginTop: 10 }}>
                  <label htmlFor="notif-dashboard-url">
                    Dashboard URL (optional deep-link opened when tapping mobile push alerts)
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

              {/* ntfy Mobile Push (iOS & Android, works off-LAN!) */}
              <div className="notif-section">
                <div className="notif-section-head">
                  <div>
                    <strong>ntfy Mobile Push (iOS &amp; Android — instant, works off-LAN)</strong>
                    <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 2 }}>
                      Install the free <code>ntfy</code> app on your phone and subscribe to a private
                      topic name below for instant lock-screen alerts anywhere.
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
                      <option value="urgent">Urgent (max / alarm)</option>
                      <option value="high">High (default)</option>
                      <option value="default">Default</option>
                      <option value="low">Low</option>
                      <option value="min">Min (silent)</option>
                    </select>
                  </div>
                  <div className="notif-field">
                    <label htmlFor="notif-ntfy-token">
                      Access Token (optional{ntfyHasToken ? ' · saved' : ''})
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
                  <strong>Pushover (iOS &amp; Android)</strong>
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
                        User Key {poHasUserKey ? '(saved)' : ''}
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
                        API Token {poHasApiToken ? '(saved)' : ''}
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
                        <option value={2}>Emergency (2 — repeats until ack)</option>
                        <option value={1}>High (1 — bypasses quiet hours)</option>
                        <option value={0}>Normal (0)</option>
                        <option value={-1}>Low (-1 — quiet)</option>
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
                    <strong>Webhooks (Discord, Slack, Custom JSON)</strong>
                  </div>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={addWebhookRow}
                  >
                    <Plus size={13} />
                    <span>Add Webhook</span>
                  </button>
                </div>

                {webhooks.length === 0 ? (
                  <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                    No outgoing webhooks configured. Add a Discord, Slack, or generic webhook URL.
                  </div>
                ) : (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                    {webhooks.map((wh, idx) => (
                      <div key={idx} className="notif-webhook-row">
                        <input
                          type="text"
                          className="input mono"
                          placeholder="Name (e.g. discord)"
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

              <div className="notif-form-footer">
                <button
                  id="btn-send-test-alert-settings"
                  type="button"
                  className="btn"
                  disabled={testing || busy}
                  onClick={() => void handleSendTest()}
                >
                  {testing ? <Loader2 size={14} className="spin" /> : <Send size={14} />}
                  <span>Send Test Alert</span>
                </button>
                <button
                  id="btn-save-notif-settings"
                  type="submit"
                  className="btn btn-primary"
                  disabled={busy}
                >
                  {busy ? <Loader2 size={14} className="spin" /> : <Check size={14} />}
                  <span>Save Notification Settings</span>
                </button>
              </div>
            </form>
          )}
        </div>
      </div>
    </div>
  )
}
