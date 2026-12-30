import {
  Activity,
  Bell,
  Check,
  ChevronDown,
  Cpu,
  GitBranch,
  Lock,
  Moon,
  Play,
  Radio,
  RefreshCw,
  Server,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Square,
  Sun,
} from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { isAndroidApp, openAndroidServerSettings } from '../androidBridge'
import type { OverviewPayload, RuntimeState, SkillsStatusPayload } from '../types'
import { SandboxBackendBadge } from './UIVerificationPanel'

interface TopBarProps {
  overview: OverviewPayload | null
  runtime: RuntimeState | null
  skillsStatus: SkillsStatusPayload | null
  connected: boolean
  selectedProfile: string
  onProfileChange: (profile: string) => void
  onOpenRepoModal: () => void
  onOpenGitHubModal: () => void
  onOpenSkillsModal: () => void
  onOpenNotifications: () => void
  unreadNotifications: number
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
  skillsStatus,
  connected,
  selectedProfile,
  onProfileChange,
  onOpenRepoModal,
  onOpenGitHubModal,
  onOpenSkillsModal,
  onOpenNotifications,
  unreadNotifications,
  onRunNext,
  onToggleDaemon,
  onRefresh,
  refreshing,
  busyAction,
  theme,
  onToggleTheme,
}: TopBarProps) {
  const [profileMenuOpen, setProfileMenuOpen] = useState(false)
  const profileWrapRef = useRef<HTMLDivElement | null>(null)
  const profileBtnRef = useRef<HTMLButtonElement | null>(null)

  const isRunning = runtime?.worker_state === 'running'
  const daemonRunning = runtime?.daemon.running ?? false
  const inAndroidApp = isAndroidApp()
  const ghAuth = overview?.github_auth
  const isAppAuth = ghAuth?.mode === 'app' || ghAuth?.mode === 'demo'

  const activePrimaryModel =
    overview?.roles?.build?.model ?? overview?.roles?.developer?.model ?? ''

  useEffect(() => {
    if (!profileMenuOpen) return

    const onPointerDown = (e: PointerEvent) => {
      if (profileWrapRef.current && !profileWrapRef.current.contains(e.target as Node)) {
        setProfileMenuOpen(false)
      }
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        setProfileMenuOpen(false)
        profileBtnRef.current?.focus()
      }
    }

    document.addEventListener('pointerdown', onPointerDown)
    window.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [profileMenuOpen])

  const getProfileModelSummary = (profileName: string): string | null => {
    const info = overview?.profiles?.[profileName]
    if (info) {
      if (info.models.length > 1) {
        return `${info.build_model} (+${info.models.length - 1} split)`
      }
      return info.build_model || info.default_model || null
    }
    if (profileName === selectedProfile && activePrimaryModel) {
      return activePrimaryModel
    }
    return null
  }

  return (
    <header className="topbar">
      <div className="topbar-left">
        <div className="brand-mark">
          <div className="brand-icon" aria-hidden="true">
            <Activity size={16} strokeWidth={2.4} />
          </div>
          <div>
            <div className="brand-title">VibeFab</div>
          </div>
        </div>

        {overview && (
          <button
            id="btn-repo-switcher"
            type="button"
            className="repo-switcher-btn"
            onClick={onOpenRepoModal}
            title="Switch repository or configure local folder"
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
            title="GitHub App authentication and webhooks"
          >
            {isAppAuth ? <ShieldCheck size={13} /> : <ShieldAlert size={13} />}
            <span>
              {ghAuth?.mode === 'app'
                ? `App: ${ghAuth.app_slug || ghAuth.app_id || 'connected'}`
                : ghAuth?.mode === 'demo'
                  ? 'Demo app'
                  : ghAuth?.mode === 'token'
                    ? 'Token auth'
                    : 'Connect GitHub App'}
            </span>
          </button>
        )}

        {overview && skillsStatus && (
          <button
            id="btn-skills-status"
            type="button"
            className={`auth-status-btn ${
              skillsStatus.report.ready && skillsStatus.report.has_agents_md
                ? 'is-app'
                : 'is-token'
            }`}
            onClick={onOpenSkillsModal}
            title={skillsStatus.summary_line}
          >
            <Sparkles size={13} />
            <span>
              {skillsStatus.report.ready && skillsStatus.report.has_agents_md
                ? 'Skills: Ready'
                : skillsStatus.report.ready
                  ? 'Add AGENTS.md'
                  : `Onboard (${
                      skillsStatus.report.missing_required.length +
                      skillsStatus.report.invalid_required.length
                    })`}
            </span>
          </button>
        )}

        {overview?.sandbox && (
          <SandboxBackendBadge
            backend={overview.sandbox.backend}
            title={`Sandbox backend: ${overview.sandbox.backend}${
              overview.sandbox.xvfb ? ' (Xvfb)' : ''
            }`}
          />
        )}

        {overview?.demo_mode && (
          <span className="demo-tag" id="demo-mode-badge" title="Simulated demo mode">
            Demo mode
          </span>
        )}
      </div>

      <div className="topbar-controls">
        <div
          className="repo-pill"
          title={connected ? 'Connected to live updates' : 'Reconnecting...'}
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
                  ? 'Daemon running'
                  : 'Idle'}
          </span>
        </div>

        {overview && overview.available_profiles.length > 0 && (
          <div className="profile-dropdown-wrap" ref={profileWrapRef}>
            <button
              ref={profileBtnRef}
              id="profile-selector"
              type="button"
              className={`profile-switcher-btn ${profileMenuOpen ? 'open' : ''} ${
                isRunning ? 'is-locked' : ''
              }`}
              aria-label="Model profile"
              aria-haspopup="listbox"
              aria-expanded={profileMenuOpen}
              aria-controls="profile-dropdown-menu"
              onClick={() => setProfileMenuOpen((prev) => !prev)}
              title={
                isRunning
                  ? `Active profile: ${selectedProfile} (locked while a run is active)`
                  : `Active profile: ${selectedProfile}${
                      activePrimaryModel ? ` (${activePrimaryModel})` : ''
                    }`
              }
            >
              <span className="profile-switcher-left">
                <Cpu size={13} />
                <span className="profile-switcher-prefix">Profile</span>
                <span className="profile-switcher-name">{selectedProfile}</span>
              </span>
              <span className="profile-switcher-right">
                {isRunning && <Lock size={11} className="profile-lock-icon" aria-hidden="true" />}
                <ChevronDown
                  size={13}
                  className={`profile-chevron ${profileMenuOpen ? 'open' : ''}`}
                  aria-hidden="true"
                />
              </span>
            </button>

            {profileMenuOpen && (
              <div
                id="profile-dropdown-menu"
                className="profile-menu"
                role="listbox"
                aria-label="Model profiles"
              >
                <div className="profile-menu-header">
                  <span>Model profiles</span>
                  <span className="profile-menu-count">{overview.available_profiles.length}</span>
                </div>

                {isRunning && (
                  <div className="profile-menu-notice" role="status">
                    <Lock size={12} />
                    <span>Profile switching is locked while a run is active.</span>
                  </div>
                )}

                <div className="profile-menu-list">
                  {overview.available_profiles.map((p) => {
                    const isSelected = p === selectedProfile
                    const summary = getProfileModelSummary(p)
                    return (
                      <button
                        key={p}
                        type="button"
                        role="option"
                        aria-selected={isSelected}
                        className={`profile-menu-item ${isSelected ? 'active' : ''}`}
                        disabled={isRunning || busyAction}
                        onClick={() => {
                          setProfileMenuOpen(false)
                          if (!isSelected) {
                            onProfileChange(p)
                          }
                        }}
                      >
                        <div className="profile-menu-item-main">
                          <span className="profile-menu-item-name mono">{p}</span>
                          {summary && (
                            <span className="profile-menu-item-model mono" title={summary}>
                              {summary}
                            </span>
                          )}
                        </div>
                        {isSelected && (
                          <Check size={14} className="profile-menu-check" aria-hidden="true" />
                        )}
                      </button>
                    )
                  })}
                </div>

                {overview.available_profiles.length <= 1 && (
                  <div className="profile-menu-footer">
                    Add more entries under <code>profiles:</code> in <code>vibefab.yml</code> to
                    switch profiles.
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        <button
          id="btn-run-next"
          type="button"
          className="btn btn-primary"
          onClick={onRunNext}
          disabled={isRunning || busyAction}
          title="Run the next ready issue (rework runs first)"
        >
          <Play size={14} />
          <span>Run next</span>
        </button>

        <button
          id="btn-toggle-daemon"
          type="button"
          className={`btn ${daemonRunning ? 'btn-danger' : ''}`}
          onClick={onToggleDaemon}
          disabled={busyAction}
          title={daemonRunning ? 'Stop polling daemon' : 'Start polling daemon'}
        >
          {daemonRunning ? <Square size={13} /> : <Radio size={14} />}
          <span>{daemonRunning ? 'Stop daemon' : 'Start daemon'}</span>
        </button>

        <button
          id="btn-notifications"
          type="button"
          className={`btn btn-icon notif-bell-btn ${unreadNotifications > 0 ? 'has-unread' : ''}`}
          onClick={onOpenNotifications}
          title={
            unreadNotifications > 0
              ? `${unreadNotifications} unread ${unreadNotifications === 1 ? 'alert' : 'alerts'}`
              : 'Alerts and push settings'
          }
          aria-label={
            unreadNotifications > 0
              ? `Alerts (${unreadNotifications} unread)`
              : 'Alerts'
          }
        >
          <Bell size={15} />
          {unreadNotifications > 0 && (
            <span className="notif-badge" aria-hidden="true">
              {unreadNotifications > 99 ? '99+' : unreadNotifications}
            </span>
          )}
        </button>

        <button
          id="btn-refresh-board"
          type="button"
          className="btn btn-icon"
          onClick={onRefresh}
          disabled={refreshing}
          title="Refresh issues"
          aria-label="Refresh issues"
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
            title="Server and app settings"
            aria-label="Server settings"
          >
            <Server size={15} />
          </button>
        )}
      </div>
    </header>
  )
}
