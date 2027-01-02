import {
  Activity,
  Bell,
  Check,
  ChevronDown,
  ChevronRight,
  Code2,
  Cpu,
  GitBranch,
  Lock,
  MessageSquareText,
  Moon,
  Pause,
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
import { memo, useEffect, useRef, useState } from 'react'
import { isAndroidApp, openAndroidServerSettings } from '../androidBridge'
import { useSummaryContext } from '../summaryStore'
import type {
  ActiveRunState,
  FactoryPauseState,
  OverviewPayload,
  SkillsStatusPayload,
} from '../types'
import { SandboxBackendBadge } from './UIVerificationPanel'

interface TopBarProps {
  overview: OverviewPayload | null
  workerBusy: boolean
  daemonRunning: boolean
  pauseState?: FactoryPauseState | null
  activeRuns?: ActiveRunState[]
  maxParallelIssues?: number
  activeRunIssueNumber: number | null
  activeRunStage?: string | null
  activeRunTitle?: string | null
  activeRunParentIssueNumber?: number | null
  activeRunParentTitle?: string | null
  activeRunSummary?: string | null
  skillsStatus: SkillsStatusPayload | null
  connected: boolean
  selectedProfile: string
  onProfileChange: (profile: string) => void
  onOpenRepoModal: () => void
  onOpenGitHubModal: () => void
  onOpenSkillsModal: () => void
  onOpenAudit?: () => void
  onOpenMonitor?: () => void
  onReconnect?: () => void
  onOpenNotifications: () => void
  unreadNotifications: number
  onRunNext: () => void
  onToggleDaemon: () => void
  onTogglePause: () => void
  onRefresh: () => void
  refreshing: boolean
  busyAction: boolean
  theme: 'light' | 'dark'
  onToggleTheme: () => void
}

export const TopBar = memo(function TopBar({
  overview,
  workerBusy,
  daemonRunning,
  pauseState = null,
  activeRuns = [],
  maxParallelIssues = 1,
  activeRunIssueNumber,
  activeRunStage,
  activeRunTitle,
  activeRunParentIssueNumber,
  activeRunParentTitle,
  activeRunSummary,
  skillsStatus,
  connected,
  selectedProfile,
  onProfileChange,
  onOpenRepoModal,
  onOpenGitHubModal,
  onOpenSkillsModal,
  onOpenAudit,
  onOpenMonitor,
  onReconnect,
  onOpenNotifications,
  unreadNotifications,
  onRunNext,
  onToggleDaemon,
  onTogglePause,
  onRefresh,
  refreshing,
  busyAction,
  theme,
  onToggleTheme,
}: TopBarProps) {
  const [profileMenuOpen, setProfileMenuOpen] = useState(false)
  const [workspaceMenuOpen, setWorkspaceMenuOpen] = useState(false)
  const profileWrapRef = useRef<HTMLDivElement | null>(null)
  const profileBtnRef = useRef<HTMLButtonElement | null>(null)
  const workspaceWrapRef = useRef<HTMLDivElement | null>(null)
  const workspaceBtnRef = useRef<HTMLButtonElement | null>(null)

  const activeCount = activeRuns.length > 0 ? activeRuns.length : workerBusy ? 1 : 0
  const isRunning = activeCount > 0
  const effectiveCap = Math.max(1, maxParallelIssues)
  const atCapacity = activeCount >= effectiveCap
  const inAndroidApp = isAndroidApp()
  const { mode: summaryMode, toggleMode: toggleSummaryMode, summarizerStatus } = useSummaryContext()
  const ghAuth = overview?.github_auth
  const isAppAuth = ghAuth?.mode === 'app' || ghAuth?.mode === 'demo'
  const isTokenAuth = ghAuth?.mode === 'token'
  const authUnconfigured = Boolean(overview && !isAppAuth && !isTokenAuth)
  const authNeedsAttention = Boolean(overview && !isAppAuth)

  const skillsMissingCount = skillsStatus
    ? skillsStatus.report.missing_required.length + skillsStatus.report.invalid_required.length
    : 0
  const skillsFullyReady = Boolean(
    skillsStatus && skillsStatus.report.ready && skillsStatus.report.has_agents_md,
  )
  const skillsNeedsAttention = Boolean(skillsStatus && !skillsFullyReady)
  const setupAttentionCount = (authNeedsAttention ? 1 : 0) + (skillsNeedsAttention ? 1 : 0)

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

  useEffect(() => {
    if (!workspaceMenuOpen) return

    const onPointerDown = (e: PointerEvent) => {
      if (workspaceWrapRef.current && !workspaceWrapRef.current.contains(e.target as Node)) {
        setWorkspaceMenuOpen(false)
      }
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        setWorkspaceMenuOpen(false)
        workspaceBtnRef.current?.focus()
      }
    }

    document.addEventListener('pointerdown', onPointerDown)
    window.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [workspaceMenuOpen])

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

  const ghAuthDetail =
    ghAuth?.mode === 'app'
      ? `App: ${ghAuth.app_slug || ghAuth.app_id || 'connected'}`
      : ghAuth?.mode === 'demo'
        ? 'Demo app'
        : ghAuth?.mode === 'token'
          ? 'Token auth'
          : 'Not connected'

  const skillsDetail = skillsStatus
    ? skillsFullyReady
      ? 'Ready'
      : skillsStatus.report.ready
        ? 'Add AGENTS.md'
        : `Onboard (${skillsMissingCount})`
    : null

  const workspaceTriggerLabel = (() => {
    if (setupAttentionCount >= 2) return `Setup (${setupAttentionCount})`
    if (authUnconfigured) return 'Connect App'
    if (isTokenAuth) return 'Token auth'
    if (skillsNeedsAttention && skillsStatus) {
      return skillsStatus.report.ready ? 'Add AGENTS.md' : `Onboard (${skillsMissingCount})`
    }
    return 'Setup'
  })()

  const workspaceTriggerTone = authUnconfigured
    ? 'is-unconfigured'
    : setupAttentionCount > 0
      ? 'is-attention'
      : 'is-ready'

  const workspaceTooltipParts = [ghAuthDetail]
  if (skillsStatus) {
    workspaceTooltipParts.push(skillsStatus.summary_line)
  }
  if (overview?.sandbox) {
    workspaceTooltipParts.push(
      `Sandbox: ${overview.sandbox.backend}${overview.sandbox.xvfb ? ' (Xvfb)' : ''}`,
    )
  }

  const stageBadge = activeRunStage
    ? activeRunStage.charAt(0).toUpperCase() + activeRunStage.slice(1)
    : null

  const multiRunTooltip =
    activeRuns.length > 1
      ? activeRuns
          .map((r) => {
            const st = r.paused
              ? 'Paused'
              : r.current_stage
                ? r.current_stage.charAt(0).toUpperCase() + r.current_stage.slice(1)
                : 'Running'
            return `#${r.issue_number} (${st})`
          })
          .join(' · ')
      : ''

  const factoryPaused = Boolean(pauseState?.paused)
  const isPausing = pauseState?.state === 'pausing'
  const pausedRunCount = pauseState?.paused_count ?? 0
  const pauseTotalActive = pauseState?.active_count ?? activeCount
  const individuallyPausedCount = !factoryPaused
    ? activeRuns.filter((r) => Boolean(r.paused)).length
    : 0
  const activeRunningCount = Math.max(0, activeCount - individuallyPausedCount)

  const statusLabel = !connected
    ? 'Offline'
    : isPausing
      ? `Pausing (${pausedRunCount}/${pauseTotalActive})`
      : factoryPaused
        ? activeCount > 0
          ? `Paused (${activeCount})`
          : 'Paused'
        : individuallyPausedCount > 0
          ? activeRunningCount > 0
            ? `${activeRunningCount} running · ${individuallyPausedCount} paused`
            : `${individuallyPausedCount} paused`
          : activeCount > 1
            ? `${activeCount} running`
            : isRunning
              ? `${
                  activeRunParentIssueNumber != null
                    ? `Running #${activeRunParentIssueNumber} · #${activeRunIssueNumber ?? ''}`
                    : `Running #${activeRunIssueNumber ?? ''}`
                }${stageBadge ? ` · ${stageBadge}` : ''}`
              : daemonRunning
                ? 'Polling'
                : 'Idle'

  const statusTitle = !connected
    ? onReconnect
      ? 'Disconnected — click to reconnect now'
      : 'Disconnected — reconnecting to live updates...'
    : isPausing
      ? `Pausing factory — new work paused; ${pausedRunCount}/${pauseTotalActive} active run(s) parked, waiting for current turn/command to finish`
      : factoryPaused
        ? activeCount > 0
          ? `Factory paused — ${activeCount} active run(s) parked cleanly with full context; no new work will start`
          : `Factory paused — no new work will be started${daemonRunning ? ' (daemon paused)' : ''}`
        : activeCount > 1
          ? `${activeCount}/${effectiveCap} slots occupied${
              individuallyPausedCount > 0 ? ` (${individuallyPausedCount} paused)` : ''
            }: ${multiRunTooltip} — click to open Live monitor Summary`
          : isRunning
            ? activeRunSummary
              ? `${activeRunSummary}${stageBadge ? ` · Stage: ${stageBadge}` : ''} — click to open Live monitor`
              : activeRunParentIssueNumber != null
                ? `Task #${activeRunIssueNumber ?? ''}${activeRunTitle ? ` (${activeRunTitle})` : ''} for parent story #${activeRunParentIssueNumber}${activeRunParentTitle ? ` (${activeRunParentTitle})` : ''}${stageBadge ? ` · Stage: ${stageBadge}` : ''} — click to open Live monitor`
                : `Issue #${activeRunIssueNumber ?? ''}${activeRunTitle ? ` (${activeRunTitle})` : ''}${stageBadge ? ` · Stage: ${stageBadge}` : ''} — click to open Live monitor`
            : daemonRunning
              ? 'Polling daemon active — connected to live updates'
              : 'Idle — connected to live updates'

  const limitsSummary = overview
    ? `${
        overview.guardrails.max_rework_cycles > 0
          ? `${overview.guardrails.max_rework_cycles} rework`
          : `stagnation ≤ ${overview.guardrails.max_stagnant_cycles ?? 3}`
      }${
        (overview.guardrails.max_wall_time_seconds ?? 0) > 0
          ? ` · ${Math.round((overview.guardrails.max_wall_time_seconds ?? 0) / 60)}m`
          : ''
      } · ${(overview.guardrails.max_tokens_per_issue / 1000).toFixed(0)}k tok · $${overview.guardrails.max_cost_usd_per_issue.toFixed(2)}`
    : null

  return (
    <header className="topbar">
      <div className="topbar-left">
        <div className="brand-mark">
          <div className="brand-icon" aria-hidden="true">
            <Activity size={16} strokeWidth={2.4} />
          </div>
          <div className="brand-title">VibeFab</div>
        </div>

        {overview && <span className="topbar-divider" aria-hidden="true" />}

        {overview && (
          <button
            id="btn-repo-switcher"
            type="button"
            className="repo-switcher-btn"
            onClick={onOpenRepoModal}
            title={`${overview.target_repo} (${overview.default_branch}) — Switch repository or configure local folder`}
          >
            <GitBranch size={13} className="repo-switcher-icon" aria-hidden="true" />
            <span className="repo-switcher-name">{overview.target_repo}</span>
            <span className="repo-branch">/{overview.default_branch}</span>
            <ChevronDown size={13} className="repo-switcher-chevron" aria-hidden="true" />
          </button>
        )}

        {overview && (
          <div className="workspace-status-wrap" ref={workspaceWrapRef}>
            <button
              ref={workspaceBtnRef}
              id="btn-workspace-status"
              type="button"
              className={`workspace-status-btn ${workspaceTriggerTone} ${
                workspaceMenuOpen ? 'open' : ''
              }`}
              aria-haspopup="menu"
              aria-expanded={workspaceMenuOpen}
              aria-controls="workspace-status-menu"
              onClick={() => {
                setProfileMenuOpen(false)
                setWorkspaceMenuOpen((prev) => !prev)
              }}
              title={workspaceTooltipParts.join(' · ')}
            >
              {authNeedsAttention ? (
                <ShieldAlert size={13} className="workspace-status-icon" aria-hidden="true" />
              ) : skillsNeedsAttention ? (
                <Sparkles size={13} className="workspace-status-icon" aria-hidden="true" />
              ) : (
                <ShieldCheck size={13} className="workspace-status-icon" aria-hidden="true" />
              )}
              <span>{workspaceTriggerLabel}</span>
              <ChevronDown
                size={12}
                className={`profile-chevron ${workspaceMenuOpen ? 'open' : ''}`}
                aria-hidden="true"
              />
            </button>

            {workspaceMenuOpen && (
              <div
                id="workspace-status-menu"
                className="workspace-status-menu"
                role="menu"
                aria-label="Workspace environment and setup"
              >
                <div className="profile-menu-header">
                  <span>Workspace setup</span>
                  <span
                    className={`workspace-health-pill ${
                      setupAttentionCount === 0 ? 'is-ready' : authUnconfigured ? 'is-error' : 'is-warn'
                    }`}
                  >
                    {setupAttentionCount === 0
                      ? 'Healthy'
                      : `${setupAttentionCount} ${setupAttentionCount === 1 ? 'issue' : 'issues'}`}
                  </span>
                </div>

                <div className="workspace-status-list">
                  <button
                    id="btn-github-app-status"
                    type="button"
                    role="menuitem"
                    className="workspace-menu-row"
                    onClick={() => {
                      setWorkspaceMenuOpen(false)
                      onOpenGitHubModal()
                    }}
                  >
                    <span
                      className={`workspace-row-icon ${
                        isAppAuth ? 'is-ready' : isTokenAuth ? 'is-warn' : 'is-error'
                      }`}
                      aria-hidden="true"
                    >
                      {isAppAuth ? <ShieldCheck size={14} /> : <ShieldAlert size={14} />}
                    </span>
                    <span className="workspace-row-body">
                      <span className="workspace-row-title">GitHub Auth</span>
                      <span className="workspace-row-sub mono" title={ghAuthDetail}>
                        {ghAuthDetail}
                      </span>
                    </span>
                    <span
                      className={`badge ${
                        isAppAuth
                          ? 'badge-emerald'
                          : isTokenAuth
                            ? 'badge-amber'
                            : 'badge-crimson'
                      }`}
                    >
                      {isAppAuth ? (ghAuth?.mode === 'demo' ? 'Demo' : 'Connected') : isTokenAuth ? 'Token' : 'Connect'}
                    </span>
                    <ChevronRight size={13} className="workspace-row-chevron" aria-hidden="true" />
                  </button>

                  {skillsStatus && (
                    <button
                      id="btn-skills-status"
                      type="button"
                      role="menuitem"
                      className="workspace-menu-row"
                      onClick={() => {
                        setWorkspaceMenuOpen(false)
                        onOpenSkillsModal()
                      }}
                    >
                      <span
                        className={`workspace-row-icon ${skillsFullyReady ? 'is-ready' : 'is-warn'}`}
                        aria-hidden="true"
                      >
                        <Sparkles size={14} />
                      </span>
                      <span className="workspace-row-body">
                        <span className="workspace-row-title">Repo Skills</span>
                        <span className="workspace-row-sub mono" title={skillsStatus.summary_line}>
                          {skillsStatus.summary_line}
                        </span>
                      </span>
                      <span className={`badge ${skillsFullyReady ? 'badge-emerald' : 'badge-amber'}`}>
                        {skillsDetail}
                      </span>
                      <ChevronRight size={13} className="workspace-row-chevron" aria-hidden="true" />
                    </button>
                  )}

                  {onOpenAudit && (
                    <button
                      id="btn-topbar-system-audit"
                      type="button"
                      role="menuitem"
                      className="workspace-menu-row"
                      onClick={() => {
                        setWorkspaceMenuOpen(false)
                        onOpenAudit()
                      }}
                    >
                      <span className="workspace-row-icon is-ready" aria-hidden="true">
                        <ShieldCheck size={14} />
                      </span>
                      <span className="workspace-row-body">
                        <span className="workspace-row-title">System Audit</span>
                        <span className="workspace-row-sub">
                          Whole-repo drift, parity &amp; security audit
                        </span>
                      </span>
                      <ChevronRight size={13} className="workspace-row-chevron" aria-hidden="true" />
                    </button>
                  )}

                  {overview.sandbox && (
                    <div className="workspace-menu-info-row">
                      <span className="workspace-info-label">Execution sandbox</span>
                      <span className="workspace-info-value">
                        <SandboxBackendBadge
                          backend={overview.sandbox.backend}
                          title={`Sandbox backend: ${overview.sandbox.backend}${
                            overview.sandbox.xvfb ? ' (Xvfb)' : ''
                          }`}
                        />
                        {overview.sandbox.xvfb && (
                          <span className="badge badge-slate mono">Xvfb</span>
                        )}
                      </span>
                    </div>
                  )}
                </div>

                {limitsSummary && (
                  <div className="workspace-menu-footer mono">
                    <span>Limits: {limitsSummary}</span>
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        {overview?.demo_mode && (
          <span className="demo-tag" id="demo-mode-badge" title="Simulated demo mode">
            Demo
          </span>
        )}
      </div>

      <div className="topbar-controls">
        {onOpenMonitor || onReconnect ? (
          <button
            type="button"
            className={`repo-pill status-pill is-interactive ${
              !connected
                ? 'is-offline'
                : factoryPaused
                  ? 'is-paused'
                  : isRunning
                    ? 'is-running'
                    : ''
            }`}
            onClick={() => {
              if (!connected && onReconnect) {
                onReconnect()
              } else {
                onOpenMonitor?.()
              }
            }}
            title={statusTitle}
          >
            <span
              className={`conn-dot ${
                !connected
                  ? 'offline'
                  : factoryPaused
                    ? 'paused'
                    : isRunning
                      ? 'running'
                      : ''
              }`}
            />
            <span>{statusLabel}</span>
          </button>
        ) : (
          <div
            className={`repo-pill status-pill ${
              !connected
                ? 'is-offline'
                : factoryPaused
                  ? 'is-paused'
                  : isRunning
                    ? 'is-running'
                    : ''
            }`}
            title={statusTitle}
          >
            <span
              className={`conn-dot ${
                !connected
                  ? 'offline'
                  : factoryPaused
                    ? 'paused'
                    : isRunning
                      ? 'running'
                      : ''
              }`}
            />
            <span>{statusLabel}</span>
          </div>
        )}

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
              onClick={() => {
                setWorkspaceMenuOpen(false)
                setProfileMenuOpen((prev) => !prev)
              }}
              title={
                isRunning
                  ? `Active profile: ${selectedProfile} (locked while a run is active)`
                  : `Active profile: ${selectedProfile}${
                      activePrimaryModel ? ` (${activePrimaryModel})` : ''
                    }`
              }
            >
              <span className="profile-switcher-left">
                <Cpu size={13} className="profile-switcher-icon" aria-hidden="true" />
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

        <div className="topbar-actions">
          <button
            id="btn-run-next"
            type="button"
            className="btn btn-primary"
            onClick={onRunNext}
            disabled={factoryPaused || atCapacity || busyAction}
            title={
              factoryPaused
                ? 'Factory is paused — click Resume before starting new work'
                : atCapacity
                  ? `At concurrency cap (${activeCount}/${effectiveCap} running)`
                  : 'Run the next ready issue (rework & active story siblings first)'
            }
          >
            <Play size={14} />
            <span>Run next</span>
          </button>

          <button
            id="btn-toggle-pause"
            type="button"
            className={`btn ${factoryPaused ? 'btn-pause-active' : ''}`}
            onClick={onTogglePause}
            disabled={busyAction}
            aria-pressed={factoryPaused}
            title={
              factoryPaused
                ? 'Resume all paused work at their exact step and allow new work'
                : 'Pause all in-progress work after current turn/step and stop adding new work'
            }
          >
            {factoryPaused ? <Play size={13} /> : <Pause size={13} />}
            <span>{factoryPaused ? 'Resume' : 'Pause'}</span>
          </button>

          <button
            id="btn-toggle-daemon"
            type="button"
            className={`btn ${daemonRunning ? 'btn-danger' : ''}`}
            onClick={onToggleDaemon}
            disabled={busyAction || (factoryPaused && !daemonRunning)}
            title={
              daemonRunning
                ? factoryPaused
                  ? 'Stop polling daemon (currently paused with factory)'
                  : 'Stop polling daemon'
                : factoryPaused
                  ? 'Factory is paused — click Resume before starting the daemon'
                  : 'Start polling daemon'
            }
          >
            {daemonRunning ? <Square size={13} /> : <Radio size={14} />}
            <span>{daemonRunning ? 'Stop daemon' : 'Start daemon'}</span>
          </button>
        </div>

        <span className="topbar-divider" aria-hidden="true" />

        <div className="topbar-utils">
          <button
            id="btn-summary-mode-toggle"
            type="button"
            className={`btn btn-sm topbar-summary-toggle ${
              summaryMode === 'plain' ? 'is-plain' : 'is-raw'
            }`}
            onClick={toggleSummaryMode}
            title={
              summaryMode === 'plain'
                ? `Showing plain-English summaries via local model${
                    summarizerStatus?.model ? ` (${summarizerStatus.model})` : ''
                  }. Click to show raw AI output.`
                : 'Showing raw AI output everywhere. Click to switch back to plain-English summaries.'
            }
            aria-label={
              summaryMode === 'plain'
                ? 'Plain English summaries enabled — switch to raw AI output'
                : 'Raw AI output enabled — switch to plain English summaries'
            }
            aria-pressed={summaryMode === 'plain'}
          >
            {summaryMode === 'plain' ? <MessageSquareText size={13} /> : <Code2 size={13} />}
            <span>{summaryMode === 'plain' ? 'Plain' : 'Raw'}</span>
          </button>

          <button
            id="btn-notifications"
            type="button"
            className={`btn btn-icon btn-ghost notif-bell-btn ${
              unreadNotifications > 0 ? 'has-unread' : ''
            }`}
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
            className="btn btn-icon btn-ghost"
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
      </div>
    </header>
  )
})
