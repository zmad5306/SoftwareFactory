import {
  Activity,
  ChevronDown,
  GitBranch,
  Moon,
  Play,
  Radio,
  RefreshCw,
  Server,
  ShieldAlert,
  ShieldCheck,
  Square,
  Sun,
} from 'lucide-react'
import { isAndroidApp, openAndroidServerSettings } from '../androidBridge'
import type { OverviewPayload, RuntimeState } from '../types'

interface TopBarProps {
  overview: OverviewPayload | null
  runtime: RuntimeState | null
  connected: boolean
  selectedProfile: string
  onProfileChange: (profile: string) => void
  onOpenRepoModal: () => void
  onOpenGitHubModal: () => void
  onRunNext: () => void
  onToggleDaemon: () => void
  onRefresh: () => void
  refreshing: boolean
  busyAction: boolean
  theme: 'light' | 'dark'
  onToggleTheme: () => void
}

export function TopBar({
  overview,
  runtime,
  connected,
  selectedProfile,
  onProfileChange,
  onOpenRepoModal,
  onOpenGitHubModal,
  onRunNext,
  onToggleDaemon,
  onRefresh,
  refreshing,
  busyAction,
  theme,
  onToggleTheme,
}: TopBarProps) {
  const isRunning = runtime?.worker_state === 'running'
  const daemonRunning = runtime?.daemon.running ?? false
  const inAndroidApp = isAndroidApp()
  const ghAuth = overview?.github_auth
  const isAppAuth = ghAuth?.mode === 'app' || ghAuth?.mode === 'demo'

  return (
    <header className="topbar">
      <div className="topbar-left">
        <div className="brand-mark">
          <div className="brand-icon" aria-hidden="true">
            <Activity size={16} strokeWidth={2.4} />
          </div>
          <div>
            <div className="brand-title">SoftwareFactory</div>
          </div>
        </div>

        {overview && (
          <button
            id="btn-repo-switcher"
            type="button"
            className="repo-switcher-btn"
            onClick={onOpenRepoModal}
            title="Switch active repository or configure root repos directory"
          >
            <GitBranch size={13} />
            <span>{overview.target_repo}</span>
            <span className="repo-branch">/{overview.default_branch}</span>
            <ChevronDown size={13} style={{ color: 'var(--text-muted)', marginLeft: 2 }} />
          </button>
        )}

        {overview && (
          <button
            id="btn-github-app-status"
            type="button"
            className={`auth-status-btn ${
              isAppAuth ? 'is-app' : ghAuth?.mode === 'token' ? 'is-token' : 'is-unconfigured'
            }`}
            onClick={onOpenGitHubModal}
            title="Configure GitHub App authentication, installation, and webhooks"
          >
            {isAppAuth ? <ShieldCheck size={13} /> : <ShieldAlert size={13} />}
            <span>
              {ghAuth?.mode === 'app'
                ? `App: ${ghAuth.app_slug || ghAuth.app_id || 'connected'}`
                : ghAuth?.mode === 'demo'
                  ? 'Demo App'
                  : ghAuth?.mode === 'token'
                    ? 'Token Auth'
                    : 'Connect GitHub App'}
            </span>
          </button>
        )}

        {overview?.demo_mode && (
          <span className="demo-tag" id="demo-mode-badge" title="Simulated sandbox mode">
            Demo Sandbox
          </span>
        )}
      </div>

      <div className="topbar-controls">
        <div
          className="repo-pill"
          title={connected ? 'Live SSE event stream connected' : 'Reconnecting to event stream'}
        >
          <span
            className={`conn-dot ${
              !connected ? 'offline' : isRunning ? 'running' : ''
            }`}
          />
          <span>
            {!connected
              ? 'Offline'
              : isRunning
                ? `Running #${runtime?.active_run?.issue_number ?? ''}`
                : daemonRunning
                  ? 'Daemon Active'
                  : 'Worker Idle'}
          </span>
        </div>

        {overview && overview.available_profiles.length > 0 && (
          <select
            id="profile-selector"
            className="select"
            aria-label="Model profile"
            value={selectedProfile}
            onChange={(e) => onProfileChange(e.target.value)}
            disabled={isRunning || busyAction}
            title={
              overview.available_profiles.length <= 1
                ? `Active model profile: ${selectedProfile} (add more entries under profiles: in factory.yml to switch)`
                : `Active model profile: ${selectedProfile}${
                    overview.roles?.developer?.model
                      ? ` (${overview.roles.developer.model})`
                      : ''
                  }`
            }
          >
            {overview.available_profiles.map((p) => (
              <option key={p} value={p}>
                profile: {p}
              </option>
            ))}
          </select>
        )}

        <button
          id="btn-run-next"
          type="button"
          className="btn btn-primary"
          onClick={onRunNext}
          disabled={isRunning || busyAction}
          title="Run the highest-priority eligible issue (changes-requested preempts ready)"
        >
          <Play size={14} />
          <span>Run Next</span>
        </button>

        <button
          id="btn-toggle-daemon"
          type="button"
          className={`btn ${daemonRunning ? 'btn-danger' : ''}`}
          onClick={onToggleDaemon}
          disabled={busyAction}
          title={daemonRunning ? 'Stop polling daemon' : 'Start continuous polling daemon'}
        >
          {daemonRunning ? <Square size={13} /> : <Radio size={14} />}
          <span>{daemonRunning ? 'Stop Daemon' : 'Start Daemon'}</span>
        </button>

        <button
          id="btn-refresh-board"
          type="button"
          className="btn btn-icon"
          onClick={onRefresh}
          disabled={refreshing}
          title="Refresh GitHub queue"
          aria-label="Refresh GitHub queue"
        >
          <RefreshCw size={15} className={refreshing ? 'spin' : ''} />
        </button>

        <button
          id="btn-theme-toggle"
          type="button"
          className="btn btn-icon btn-ghost"
          onClick={onToggleTheme}
          title={`Switch to ${theme === 'light' ? 'dark' : 'light'} theme`}
          aria-label="Toggle color theme"
        >
          {theme === 'light' ? <Moon size={15} /> : <Sun size={15} />}
        </button>

        {inAndroidApp && (
          <button
            id="btn-android-server-settings"
            type="button"
            className="btn btn-icon btn-ghost"
            onClick={openAndroidServerSettings}
            title="Switch SoftwareFactory server or app settings"
            aria-label="Server settings"
          >
            <Server size={15} />
          </button>
        )}
      </div>
    </header>
  )
}
