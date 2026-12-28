import {
  CheckCircle2,
  ExternalLink,
  KeyRound,
  Loader2,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  Webhook,
  X,
} from 'lucide-react'
import { useState } from 'react'
import { api } from '../api'
import type { GitHubAuthStatus } from '../types'

interface GitHubAppModalProps {
  authStatus: GitHubAuthStatus | null
  demoMode: boolean
  onClose: () => void
  onAuthChanged: (updated: GitHubAuthStatus) => void
}

export function GitHubAppModal({
  authStatus,
  demoMode,
  onClose,
  onAuthChanged,
}: GitHubAppModalProps) {
  const [tab, setTab] = useState<'status' | 'manual' | 'webhooks'>('status')
  const [busy, setBusy] = useState(false)
  const [verifying, setVerifying] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  // Manifest flow fields
  const [appName, setAppName] = useState('SoftwareFactory')
  const [orgName, setOrgName] = useState('')
  const [webhookUrl, setWebhookUrl] = useState('')
  const [manifestAutoRun, setManifestAutoRun] = useState(false)

  // Manual config fields
  const [manualAppId, setManualAppId] = useState(authStatus?.app_id || '')
  const [manualSlug, setManualSlug] = useState(authStatus?.app_slug || '')
  const [manualInstallId, setManualInstallId] = useState(
    authStatus?.installation_id ? String(authStatus.installation_id) : '',
  )
  const [keyInputMode, setKeyInputMode] = useState<'path' | 'pem'>('path')
  const [manualKeyPath, setManualKeyPath] = useState(authStatus?.private_key_path || '')
  const [manualKeyPem, setManualKeyPem] = useState('')
  const [manualWebhookSecret, setManualWebhookSecret] = useState('')
  const [manualAutoRun, setManualAutoRun] = useState(Boolean(authStatus?.webhook_auto_run))

  const status = authStatus

  const handleVerify = async () => {
    setVerifying(true)
    setError(null)
    setNotice(null)
    try {
      const updated = await api.verifyGitHubApp()
      onAuthChanged(updated)
      if (updated.error) {
        setError(updated.error)
      } else if (updated.mode === 'app') {
        setNotice(
          `Verified GitHub App ${updated.app_slug || updated.app_id}` +
            (updated.installation_ok
              ? ` — installed on ${updated.target_repo} (installation #${updated.installation_id}).`
              : '.'),
        )
      } else {
        setNotice(
          `Verified personal token${updated.user_login ? ` (@${updated.user_login})` : ''}.`,
        )
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Verification failed')
    } finally {
      setVerifying(false)
    }
  }

  const handleManifestSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const res = await api.startGitHubAppManifest({
        app_name: appName.trim() || 'SoftwareFactory',
        org: orgName.trim() || null,
        webhook_url: webhookUrl.trim() || null,
        webhook_auto_run: manifestAutoRun,
      })

      // Submit a standard browser POST form to GitHub's App Manifest creation endpoint.
      const form = document.createElement('form')
      form.method = 'POST'
      form.action = res.action_url
      const input = document.createElement('input')
      input.type = 'hidden'
      input.name = 'manifest'
      input.value = res.manifest_json
      form.appendChild(input)
      document.body.appendChild(form)
      form.submit()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to start GitHub App setup')
      setBusy(false)
    }
  }

  const handleManualSave = async (e: React.FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const parsedInstallId = manualInstallId.trim() ? Number(manualInstallId.trim()) : null
      if (manualInstallId.trim() && Number.isNaN(parsedInstallId)) {
        throw new Error('Installation ID must be a number.')
      }
      const updated = await api.configureGitHubApp({
        app_id: manualAppId.trim(),
        app_slug: manualSlug.trim() || null,
        installation_id: parsedInstallId,
        private_key_path: keyInputMode === 'path' ? manualKeyPath.trim() || null : null,
        private_key_pem: keyInputMode === 'pem' ? manualKeyPem.trim() || null : null,
        webhook_secret: manualWebhookSecret.trim() ? manualWebhookSecret.trim() : null,
        webhook_auto_run: manualAutoRun,
      })
      onAuthChanged(updated)
      setManualKeyPem('')
      setManualWebhookSecret('')
      setNotice(`Saved GitHub App configuration (App ID ${updated.app_id}).`)
      setTab('status')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save GitHub App configuration')
    } finally {
      setBusy(false)
    }
  }

  const handleDisconnect = async () => {
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const updated = await api.disconnectGitHubApp()
      onAuthChanged(updated)
      setNotice('Removed saved GitHub App credentials from .factory-state.')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to disconnect GitHub App')
    } finally {
      setBusy(false)
    }
  }

  const isAppMode = status?.mode === 'app' || status?.mode === 'demo'
  const webhookEndpointUrl =
    typeof window !== 'undefined'
      ? `${window.location.origin}${status?.webhook_endpoint || '/api/webhooks/github'}`
      : status?.webhook_endpoint || '/api/webhooks/github'

  return (
    <div className="modal-backdrop" onClick={onClose} role="dialog" aria-modal="true">
      <div className="modal-panel" onClick={(e) => e.stopPropagation()}>
        <div className="drawer-header">
          <div>
            <h2
              style={{
                margin: 0,
                fontFamily: 'var(--font-display)',
                fontSize: 17,
              }}
            >
              GitHub App Integration
            </h2>
            <p style={{ margin: '3px 0 0', fontSize: 12.5, color: 'var(--text-secondary)' }}>
              Authenticate with short-lived installation tokens, dedicated bot commit identity,
              and optional HMAC-verified webhooks.
            </p>
          </div>
          <button
            type="button"
            className="btn btn-icon btn-ghost"
            onClick={onClose}
            aria-label="Close GitHub App settings"
          >
            <X size={18} />
          </button>
        </div>

        <div className="inspector-tabs" role="tablist">
          <button
            id="gh-app-tab-status"
            type="button"
            role="tab"
            aria-selected={tab === 'status'}
            className={`inspector-tab ${tab === 'status' ? 'active' : ''}`}
            onClick={() => setTab('status')}
          >
            Status &amp; One-Click Setup
          </button>
          <button
            id="gh-app-tab-manual"
            type="button"
            role="tab"
            aria-selected={tab === 'manual'}
            className={`inspector-tab ${tab === 'manual' ? 'active' : ''}`}
            onClick={() => setTab('manual')}
          >
            Manual App Config
          </button>
          <button
            id="gh-app-tab-webhooks"
            type="button"
            role="tab"
            aria-selected={tab === 'webhooks'}
            className={`inspector-tab ${tab === 'webhooks' ? 'active' : ''}`}
            onClick={() => setTab('webhooks')}
          >
            Webhooks
          </button>
        </div>

        <div className="modal-body">
          {demoMode && (
            <div className="alert-banner info">
              Running in Demo Sandbox mode. Launch with{' '}
              <span className="mono">factory ui --config factory.yml</span> to connect a real
              GitHub App.
            </div>
          )}
          {error && <div className="alert-banner error">{error}</div>}
          {notice && <div className="alert-banner info">{notice}</div>}

          {tab === 'status' && (
            <>
              <div className="repos-dir-bar" style={{ flexDirection: 'column', alignItems: 'stretch' }}>
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 10,
                    flexWrap: 'wrap',
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    {isAppMode ? (
                      <ShieldCheck size={18} style={{ color: 'var(--tone-emerald-fg)' }} />
                    ) : (
                      <ShieldAlert size={18} style={{ color: 'var(--tone-amber-fg)' }} />
                    )}
                    <strong style={{ fontSize: 14 }}>
                      {status?.mode === 'app'
                        ? `GitHub App: ${status.app_slug || status.app_id}`
                        : status?.mode === 'demo'
                          ? 'Demo GitHub App'
                          : status?.mode === 'token'
                            ? 'Personal Token Fallback'
                            : 'GitHub Not Configured'}
                    </strong>
                    <span
                      className={`badge ${
                        isAppMode
                          ? 'badge-emerald'
                          : status?.mode === 'token'
                            ? 'badge-amber'
                            : 'badge-crimson'
                      }`}
                    >
                      {status?.mode || 'unknown'}
                    </span>
                  </div>

                  <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                    {status?.install_url && (
                      <a
                        href={status.install_url}
                        target="_blank"
                        rel="noreferrer"
                        className="btn btn-sm btn-primary"
                      >
                        <ExternalLink size={12} />
                        <span>Install on Repos</span>
                      </a>
                    )}
                    <button
                      id="btn-verify-github-app"
                      type="button"
                      className="btn btn-sm"
                      disabled={demoMode || verifying}
                      onClick={() => void handleVerify()}
                    >
                      {verifying ? (
                        <Loader2 size={12} className="spin" />
                      ) : (
                        <RefreshCw size={12} />
                      )}
                      <span>Verify</span>
                    </button>
                    {status?.stored_in_state && !demoMode && (
                      <button
                        id="btn-disconnect-github-app"
                        type="button"
                        className="btn btn-sm btn-danger"
                        disabled={busy}
                        onClick={() => void handleDisconnect()}
                      >
                        <Trash2 size={12} />
                        <span>Disconnect</span>
                      </button>
                    )}
                  </div>
                </div>

                <div className="auth-meta-grid">
                  <div>
                    <div className="form-label">Active Repo</div>
                    <div className="mono" style={{ fontSize: 12.5 }}>
                      {status?.target_repo || '-'}
                    </div>
                  </div>
                  <div>
                    <div className="form-label">Git Commit Identity</div>
                    <div className="mono" style={{ fontSize: 12.5 }}>
                      {status?.bot_name || 'SoftwareFactory'}
                    </div>
                  </div>
                  <div>
                    <div className="form-label">Owner / Scope</div>
                    <div className="mono" style={{ fontSize: 12.5 }}>
                      {status?.app_owner
                        ? `${status.app_owner} (private app)`
                        : `${status?.source || '-'} (auth_mode: ${status?.configured_mode || 'auto'})`}
                    </div>
                  </div>
                  <div>
                    <div className="form-label">Installation Status</div>
                    <div className="mono" style={{ fontSize: 12.5 }}>
                      {status?.mode === 'app'
                        ? status.installation_ok === true
                          ? `Connected (#${status.installation_id})`
                          : status.installation_ok === false
                            ? 'Not installed on repo'
                            : status.installation_id
                              ? `#${status.installation_id} (click Verify)`
                              : 'Auto-discover on verify'
                        : status?.mode === 'token'
                          ? status.token_available
                            ? 'Using GITHUB_TOKEN / gh fallback'
                            : 'No token found'
                          : '-'}
                    </div>
                  </div>
                </div>

                {status?.error && (
                  <div style={{ fontSize: 12, color: 'var(--tone-crimson-fg)', marginTop: 4 }}>
                    {status.error}
                  </div>
                )}
              </div>

              <form
                onSubmit={handleManifestSubmit}
                className="repos-dir-bar"
                style={{ flexDirection: 'column', alignItems: 'stretch', gap: 10 }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                  <CheckCircle2 size={15} style={{ color: 'var(--tone-cobalt-fg)' }} />
                  <strong style={{ fontSize: 13.5 }}>
                    Create Your Own Private GitHub App (One-Click Manifest)
                  </strong>
                </div>
                <p style={{ margin: 0, fontSize: 12, color: 'var(--text-secondary)' }}>
                  Each personal account or GitHub organization creates its own{' '}
                  <strong>private</strong> GitHub App (<span className="mono">Only on this account</span>)
                  — never a shared multi-tenant app. Pre-configures least-privilege permissions (
                  <span className="mono">contents:write</span>,{' '}
                  <span className="mono">issues:write</span>,{' '}
                  <span className="mono">pull_requests:write</span>,{' '}
                  <span className="mono">metadata:read</span>) and saves the App ID &amp; RSA key
                  locally in <span className="mono">.factory-state/</span> (mode 0600).
                </p>

                <div className="auth-meta-grid">
                  <div>
                    <label className="form-label" htmlFor="manifest-app-name">
                      App Name
                    </label>
                    <input
                      id="manifest-app-name"
                      type="text"
                      className="input"
                      style={{ width: '100%', marginTop: 4 }}
                      value={appName}
                      disabled={demoMode || busy}
                      onChange={(e) => setAppName(e.target.value)}
                      placeholder="SoftwareFactory"
                    />
                  </div>
                  <div>
                    <label className="form-label" htmlFor="manifest-org-name">
                      GitHub Organization (optional)
                    </label>
                    <input
                      id="manifest-org-name"
                      type="text"
                      className="input mono"
                      style={{ width: '100%', marginTop: 4 }}
                      value={orgName}
                      disabled={demoMode || busy}
                      onChange={(e) => setOrgName(e.target.value)}
                      placeholder="Leave blank for personal account"
                    />
                  </div>
                </div>

                <div>
                  <label className="form-label" htmlFor="manifest-webhook-url">
                    Public Webhook URL (optional — leave blank for polling only)
                  </label>
                  <input
                    id="manifest-webhook-url"
                    type="url"
                    className="input mono"
                    style={{ width: '100%', marginTop: 4 }}
                    value={webhookUrl}
                    disabled={demoMode || busy}
                    onChange={(e) => setWebhookUrl(e.target.value)}
                    placeholder="https://your-host.example.com/api/webhooks/github"
                  />
                </div>

                <label className="checkbox-row">
                  <input
                    type="checkbox"
                    checked={manifestAutoRun}
                    disabled={demoMode || busy}
                    onChange={(e) => setManifestAutoRun(e.target.checked)}
                  />
                  <span>Auto-trigger idle runs when verified webhooks arrive</span>
                </label>

                <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                  <button
                    id="btn-start-manifest-flow"
                    type="submit"
                    className="btn btn-primary"
                    disabled={demoMode || busy}
                  >
                    {busy ? <Loader2 size={14} className="spin" /> : <KeyRound size={14} />}
                    <span>Create GitHub App on GitHub</span>
                  </button>
                </div>
              </form>
            </>
          )}

          {tab === 'manual' && (
            <form
              onSubmit={handleManualSave}
              className="repos-dir-bar"
              style={{ flexDirection: 'column', alignItems: 'stretch', gap: 10 }}
            >
              <p style={{ margin: 0, fontSize: 12, color: 'var(--text-secondary)' }}>
                Connect an existing GitHub App by supplying its App ID and RSA private key (
                <span className="mono">.pem</span> file path on the server or pasted PEM contents).
                Saved to <span className="mono">.factory-state/github_app.json</span> (0600).
              </p>

              <div className="auth-meta-grid">
                <div>
                  <label className="form-label" htmlFor="manual-app-id">
                    App ID *
                  </label>
                  <input
                    id="manual-app-id"
                    type="text"
                    className="input mono"
                    style={{ width: '100%', marginTop: 4 }}
                    value={manualAppId}
                    disabled={demoMode || busy}
                    onChange={(e) => setManualAppId(e.target.value)}
                    placeholder="123456"
                    required
                  />
                </div>
                <div>
                  <label className="form-label" htmlFor="manual-app-slug">
                    App Slug (optional)
                  </label>
                  <input
                    id="manual-app-slug"
                    type="text"
                    className="input mono"
                    style={{ width: '100%', marginTop: 4 }}
                    value={manualSlug}
                    disabled={demoMode || busy}
                    onChange={(e) => setManualSlug(e.target.value)}
                    placeholder="my-software-factory"
                  />
                </div>
              </div>

              <div style={{ display: 'flex', gap: 8 }}>
                <button
                  type="button"
                  className={`btn btn-sm ${keyInputMode === 'path' ? 'btn-primary' : ''}`}
                  onClick={() => setKeyInputMode('path')}
                >
                  Server .pem File Path
                </button>
                <button
                  type="button"
                  className={`btn btn-sm ${keyInputMode === 'pem' ? 'btn-primary' : ''}`}
                  onClick={() => setKeyInputMode('pem')}
                >
                  Paste PEM Key
                </button>
              </div>

              {keyInputMode === 'path' ? (
                <div>
                  <label className="form-label" htmlFor="manual-key-path">
                    Private Key Path (.pem)
                  </label>
                  <input
                    id="manual-key-path"
                    type="text"
                    className="input mono"
                    style={{ width: '100%', marginTop: 4 }}
                    value={manualKeyPath}
                    disabled={demoMode || busy}
                    onChange={(e) => setManualKeyPath(e.target.value)}
                    placeholder="/path/to/software-factory.private-key.pem"
                  />
                </div>
              ) : (
                <div>
                  <label className="form-label" htmlFor="manual-key-pem">
                    RSA Private Key (PEM)
                  </label>
                  <textarea
                    id="manual-key-pem"
                    className="input mono textarea"
                    rows={5}
                    style={{ width: '100%', marginTop: 4 }}
                    value={manualKeyPem}
                    disabled={demoMode || busy}
                    onChange={(e) => setManualKeyPem(e.target.value)}
                    placeholder="-----BEGIN RSA PRIVATE KEY-----&#10;..."
                  />
                </div>
              )}

              <div className="auth-meta-grid">
                <div>
                  <label className="form-label" htmlFor="manual-install-id">
                    Installation ID (optional — auto-discovered per repo)
                  </label>
                  <input
                    id="manual-install-id"
                    type="text"
                    className="input mono"
                    style={{ width: '100%', marginTop: 4 }}
                    value={manualInstallId}
                    disabled={demoMode || busy}
                    onChange={(e) => setManualInstallId(e.target.value)}
                    placeholder="Leave blank for multi-repo auto-discovery"
                  />
                </div>
                <div>
                  <label className="form-label" htmlFor="manual-webhook-secret">
                    Webhook Secret (optional)
                  </label>
                  <input
                    id="manual-webhook-secret"
                    type="password"
                    className="input mono"
                    style={{ width: '100%', marginTop: 4 }}
                    value={manualWebhookSecret}
                    disabled={demoMode || busy}
                    onChange={(e) => setManualWebhookSecret(e.target.value)}
                    placeholder={
                      status?.webhook_configured ? '•••••••• (already configured)' : 'Optional HMAC secret'
                    }
                  />
                </div>
              </div>

              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={manualAutoRun}
                  disabled={demoMode || busy}
                  onChange={(e) => setManualAutoRun(e.target.checked)}
                />
                <span>Auto-trigger idle runs on verified GitHub webhooks</span>
              </label>

              <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                <button
                  id="btn-save-manual-github-app"
                  type="submit"
                  className="btn btn-primary"
                  disabled={demoMode || busy || !manualAppId.trim()}
                >
                  Save GitHub App Credentials
                </button>
              </div>
            </form>
          )}

          {tab === 'webhooks' && (
            <div
              className="repos-dir-bar"
              style={{ flexDirection: 'column', alignItems: 'stretch', gap: 10 }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <Webhook size={16} style={{ color: 'var(--tone-cobalt-fg)' }} />
                <strong style={{ fontSize: 13.5 }}>Optional Webhook Receiver</strong>
                <span
                  className={`badge ${
                    status?.webhook_configured ? 'badge-emerald' : 'badge-slate'
                  }`}
                >
                  {status?.webhook_configured ? 'HMAC Secret Active' : 'Secret Not Configured'}
                </span>
              </div>

              <p style={{ margin: 0, fontSize: 12.5, color: 'var(--text-secondary)' }}>
                Polling works out-of-the-box with zero port forwarding. If you expose this server
                via a tunnel (Tailscale Funnel, Cloudflare Tunnel, ngrok, or reverse proxy), point
                your GitHub App webhook at the endpoint below for instant board refreshes and
                immediate daemon wakeups:
              </p>

              <div>
                <div className="form-label">Webhook Endpoint</div>
                <div
                  className="input mono"
                  style={{ marginTop: 4, userSelect: 'all', overflowX: 'auto' }}
                >
                  POST {webhookEndpointUrl}
                </div>
              </div>

              <div className="auth-meta-grid">
                <div>
                  <div className="form-label">Signature Header</div>
                  <div className="mono" style={{ fontSize: 12 }}>
                    X-Hub-Signature-256 (HMAC-SHA256)
                  </div>
                </div>
                <div>
                  <div className="form-label">Auto-Run on Webhook</div>
                  <div className="mono" style={{ fontSize: 12 }}>
                    {status?.webhook_auto_run ? 'Enabled' : 'Refresh & wake daemon only'}
                  </div>
                </div>
              </div>

              <div>
                <div className="form-label">Subscribed Events</div>
                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 5 }}>
                  {[
                    'issues',
                    'issue_comment',
                    'pull_request',
                    'pull_request_review',
                    'pull_request_review_comment',
                    'installation',
                  ].map((ev) => (
                    <span key={ev} className="badge badge-slate mono">
                      {ev}
                    </span>
                  ))}
                </div>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
