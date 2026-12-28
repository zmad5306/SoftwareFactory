import {
  Check,
  ExternalLink,
  FolderOpen,
  GitBranch,
  Globe,
  Loader2,
  Lock,
  Plus,
  Search,
  Trash2,
  X,
} from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { api } from '../api'
import { formatRelativeTime } from '../format'
import type { GitHubRepoEntry, ReposPayload } from '../types'

interface RepoManagerModalProps {
  reposData: ReposPayload | null
  demoMode: boolean
  workerBusy: boolean
  onClose: () => void
  onReposChanged: (updated: ReposPayload, switched: boolean) => void
}

export function RepoManagerModal({
  reposData,
  demoMode,
  workerBusy,
  onClose,
  onReposChanged,
}: RepoManagerModalProps) {
  const [tab, setTab] = useState<'local' | 'github'>('local')
  const [reposDirInput, setReposDirInput] = useState(reposData?.repos_dir || '')
  const [search, setSearch] = useState('')
  const [ghSearch, setGhSearch] = useState('')
  const [manualRepo, setManualRepo] = useState('')
  const [manualBranch, setManualBranch] = useState('main')
  const [ghRepos, setGhRepos] = useState<GitHubRepoEntry[] | null>(null)
  const [ghAuthMode, setGhAuthMode] = useState<string | null>(null)
  const [ghInstallUrl, setGhInstallUrl] = useState<string | null>(null)
  const [loadingGh, setLoadingGh] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  useEffect(() => {
    setReposDirInput(reposData?.repos_dir || '')
  }, [reposData?.repos_dir])

  useEffect(() => {
    if (tab !== 'github' || ghRepos !== null) return
    let active = true
    setLoadingGh(true)
    setError(null)
    api
      .listGitHubRepos()
      .then((res) => {
        if (active) {
          setGhRepos(res.repos)
          setGhAuthMode(res.auth_mode || null)
          setGhInstallUrl(res.install_url || null)
        }
      })
      .catch((err: Error) => {
        if (active) setError(err.message)
      })
      .finally(() => {
        if (active) setLoadingGh(false)
      })
    return () => {
      active = false
    }
  }, [tab, ghRepos])

  const filteredSaved = useMemo(() => {
    const q = search.trim().toLowerCase()
    return (reposData?.repos || []).filter((r) => {
      if (!q) return true
      return (
        r.full_name.toLowerCase().includes(q) ||
        (r.local_path || '').toLowerCase().includes(q)
      )
    })
  }, [reposData?.repos, search])

  const filteredGh = useMemo(() => {
    const q = ghSearch.trim().toLowerCase()
    return (ghRepos || []).filter((r) => {
      if (!q) return true
      return (
        r.full_name.toLowerCase().includes(q) ||
        r.description.toLowerCase().includes(q)
      )
    })
  }, [ghRepos, ghSearch])

  const handleSaveReposDir = async (e: React.FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const updated = await api.updateReposDir(reposDirInput.trim() || null)
      onReposChanged(updated, false)
      const localCount = updated.repos.filter((r) => r.source === 'local').length
      setNotice(
        updated.repos_dir
          ? `Scanned ${updated.repos_dir} — found ${localCount} git repo(s).`
          : 'Cleared root repos directory.',
      )
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to update repos directory')
    } finally {
      setBusy(false)
    }
  }

  const handleSelectRepo = async (fullName: string, defaultBranch?: string) => {
    setBusy(true)
    setError(null)
    try {
      const updated = await api.selectRepo(fullName, defaultBranch)
      onReposChanged(updated, true)
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : `Failed to switch to ${fullName}`)
    } finally {
      setBusy(false)
    }
  }

  const handleAddCustom = async (
    fullName: string,
    defaultBranch: string,
    source: string,
  ) => {
    if (!fullName.trim()) return
    setBusy(true)
    setError(null)
    try {
      const updated = await api.addCustomRepo(fullName.trim(), defaultBranch.trim() || 'main', true, source)
      onReposChanged(updated, true)
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : `Failed to add ${fullName}`)
    } finally {
      setBusy(false)
    }
  }

  const handleRemoveCustom = async (fullName: string) => {
    setBusy(true)
    setError(null)
    try {
      const updated = await api.removeCustomRepo(fullName)
      onReposChanged(updated, false)
    } catch (err) {
      setError(err instanceof Error ? err.message : `Failed to remove ${fullName}`)
    } finally {
      setBusy(false)
    }
  }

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
              Repositories &amp; Root Directory
            </h2>
            <p style={{ margin: '3px 0 0', fontSize: 12.5, color: 'var(--text-secondary)' }}>
              Switch the active target repository or configure a local root folder to scan on your
              AI server. Settings persist in <span className="mono">.factory-state/ui_settings.json</span>.
            </p>
          </div>
          <button
            type="button"
            className="btn btn-icon btn-ghost"
            onClick={onClose}
            aria-label="Close repository switcher"
          >
            <X size={18} />
          </button>
        </div>

        <div className="inspector-tabs" role="tablist">
          <button
            id="repo-tab-local"
            type="button"
            role="tab"
            aria-selected={tab === 'local'}
            className={`inspector-tab ${tab === 'local' ? 'active' : ''}`}
            onClick={() => setTab('local')}
          >
            Local &amp; Saved ({reposData?.repos.length ?? 0})
          </button>
          <button
            id="repo-tab-github"
            type="button"
            role="tab"
            aria-selected={tab === 'github'}
            className={`inspector-tab ${tab === 'github' ? 'active' : ''}`}
            onClick={() => setTab('github')}
          >
            Add / Browse GitHub
          </button>
        </div>

        <div className="modal-body">
          {workerBusy && (
            <div className="alert-banner error" style={{ marginBottom: 12 }}>
              A pipeline run is actively executing. Wait for it to finish before switching repos.
            </div>
          )}
          {demoMode && (
            <div className="alert-banner info" style={{ marginBottom: 12 }}>
              Running in Demo Sandbox mode. Launch with <span className="mono">factory ui --config factory.yml</span> to switch live repositories.
            </div>
          )}
          {error && <div className="alert-banner error">{error}</div>}
          {notice && <div className="alert-banner info">{notice}</div>}

          {tab === 'local' && (
            <>
              {/* Root Repos Directory Config */}
              <form onSubmit={handleSaveReposDir} className="repos-dir-bar">
                <div style={{ flex: 1, minWidth: 0 }}>
                  <label className="form-label" htmlFor="repos-dir-input">
                    Root Repositories Directory (scanned 1–2 levels deep for GitHub checkouts)
                  </label>
                  <div style={{ display: 'flex', gap: 8, marginTop: 5 }}>
                    <div className="search-wrap" style={{ flex: 1 }}>
                      <FolderOpen size={14} />
                      <input
                        id="repos-dir-input"
                        type="text"
                        className="input mono"
                        style={{ width: '100%' }}
                        placeholder="/home/user/repos or ~/Projects"
                        value={reposDirInput}
                        disabled={demoMode || busy}
                        onChange={(e) => setReposDirInput(e.target.value)}
                      />
                    </div>
                    <button
                      id="btn-save-repos-dir"
                      type="submit"
                      className="btn btn-primary"
                      disabled={demoMode || busy}
                    >
                      Save &amp; Scan
                    </button>
                  </div>
                </div>
              </form>

              {/* Filter & List */}
              <div className="search-wrap" style={{ marginBottom: 10 }}>
                <Search size={14} />
                <input
                  id="repo-local-search"
                  type="text"
                  className="input"
                  style={{ width: '100%' }}
                  placeholder="Filter discovered and saved repositories..."
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                />
              </div>

              <div className="repo-list">
                {filteredSaved.length === 0 ? (
                  <div className="col-empty">
                    No matching repositories. Set a Root Repositories Directory above or browse
                    GitHub in the next tab.
                  </div>
                ) : (
                  filteredSaved.map((repo) => (
                    <div
                      key={repo.full_name}
                      className={`repo-item-row ${repo.active ? 'active' : ''}`}
                    >
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
                          <span className="mono" style={{ fontWeight: 700, fontSize: 13 }}>
                            {repo.full_name}
                          </span>
                          <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                            <GitBranch size={11} style={{ verticalAlign: 'middle' }} />{' '}
                            {repo.default_branch}
                          </span>
                          <span
                            className={`badge badge-${
                              repo.source === 'local'
                                ? 'emerald'
                                : repo.source === 'config'
                                  ? 'cobalt'
                                  : 'slate'
                            }`}
                          >
                            {repo.source}
                          </span>
                          {repo.has_factory_yml && (
                            <span className="badge badge-teal mono">.factory.yml</span>
                          )}
                          {repo.has_agents_md && (
                            <span className="badge badge-slate mono">AGENTS.md</span>
                          )}
                        </div>
                        {repo.local_path && (
                          <div
                            className="mono"
                            style={{
                              fontSize: 11,
                              color: 'var(--text-muted)',
                              marginTop: 3,
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                              whiteSpace: 'nowrap',
                            }}
                            title={repo.local_path}
                          >
                            {repo.local_path}
                          </div>
                        )}
                      </div>

                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
                        {repo.removable && !demoMode && (
                          <button
                            type="button"
                            className="btn btn-sm btn-icon btn-ghost"
                            disabled={busy}
                            title="Remove from saved list"
                            onClick={() => handleRemoveCustom(repo.full_name)}
                          >
                            <Trash2 size={13} />
                          </button>
                        )}
                        {repo.active ? (
                          <span className="badge badge-emerald">
                            <Check size={12} /> Active
                          </span>
                        ) : (
                          <button
                            type="button"
                            className="btn btn-sm btn-primary"
                            disabled={demoMode || workerBusy || busy}
                            onClick={() => handleSelectRepo(repo.full_name, repo.default_branch)}
                          >
                            Switch
                          </button>
                        )}
                      </div>
                    </div>
                  ))
                )}
              </div>
            </>
          )}

          {tab === 'github' && (
            <>
              {/* Manual owner/repo quick-add */}
              <form
                className="repos-dir-bar"
                onSubmit={(e) => {
                  e.preventDefault()
                  void handleAddCustom(manualRepo, manualBranch, 'custom')
                }}
              >
                <div style={{ flex: 1 }}>
                  <label className="form-label" htmlFor="manual-repo-input">
                    Add Any GitHub Repository (`owner/repo`)
                  </label>
                  <div style={{ display: 'flex', gap: 8, marginTop: 5 }}>
                    <input
                      id="manual-repo-input"
                      type="text"
                      className="input mono"
                      style={{ flex: 1 }}
                      placeholder="owner/repository"
                      value={manualRepo}
                      disabled={demoMode || workerBusy || busy}
                      onChange={(e) => setManualRepo(e.target.value)}
                    />
                    <input
                      id="manual-branch-input"
                      type="text"
                      className="input mono"
                      style={{ width: 110 }}
                      placeholder="main"
                      value={manualBranch}
                      disabled={demoMode || workerBusy || busy}
                      onChange={(e) => setManualBranch(e.target.value)}
                    />
                    <button
                      id="btn-add-custom-repo"
                      type="submit"
                      className="btn btn-primary"
                      disabled={demoMode || workerBusy || busy || !manualRepo.includes('/')}
                    >
                      <Plus size={14} />
                      <span>Add &amp; Switch</span>
                    </button>
                  </div>
                </div>
              </form>

              {/* Live GitHub App / Account Repos */}
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 8,
                  flexWrap: 'wrap',
                  marginBottom: 4,
                }}
              >
                <span style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                  {ghAuthMode === 'app'
                    ? 'Showing repositories from your GitHub App installations'
                    : ghAuthMode === 'token'
                      ? 'Showing repositories via personal token fallback'
                      : 'GitHub repositories'}
                </span>
                {ghInstallUrl && (
                  <a
                    href={ghInstallUrl}
                    target="_blank"
                    rel="noreferrer"
                    className="btn btn-sm btn-ghost"
                  >
                    <ExternalLink size={12} />
                    <span>Manage App Repo Access</span>
                  </a>
                )}
              </div>

              <div className="search-wrap" style={{ marginBottom: 10 }}>
                <Search size={14} />
                <input
                  id="repo-github-search"
                  type="text"
                  className="input"
                  style={{ width: '100%' }}
                  placeholder={
                    ghAuthMode === 'app'
                      ? 'Search repositories installed on your GitHub App...'
                      : 'Search your GitHub repositories...'
                  }
                  value={ghSearch}
                  onChange={(e) => setGhSearch(e.target.value)}
                />
              </div>

              <div className="repo-list">
                {loadingGh ? (
                  <div className="col-empty" style={{ display: 'flex', justifyContent: 'center', gap: 8 }}>
                    <Loader2 size={15} className="spin" />
                    <span>Fetching repositories from GitHub...</span>
                  </div>
                ) : filteredGh.length === 0 ? (
                  <div className="col-empty">No matching GitHub repositories found.</div>
                ) : (
                  filteredGh.map((repo) => {
                    const isActive =
                      repo.full_name.toLowerCase() === (reposData?.active_repo || '').toLowerCase()
                    return (
                      <div
                        key={repo.full_name}
                        className={`repo-item-row ${isActive ? 'active' : ''}`}
                      >
                        <div style={{ minWidth: 0, flex: 1 }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
                            <span className="mono" style={{ fontWeight: 700, fontSize: 13 }}>
                              {repo.full_name}
                            </span>
                            <span className="badge badge-slate">
                              {repo.private ? <Lock size={10} /> : <Globe size={10} />}
                              {repo.private ? 'Private' : 'Public'}
                            </span>
                            <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                              {repo.default_branch} · {formatRelativeTime(repo.updated_at)}
                            </span>
                          </div>
                          {repo.description && (
                            <div
                              style={{
                                fontSize: 12,
                                color: 'var(--text-secondary)',
                                marginTop: 3,
                                overflow: 'hidden',
                                textOverflow: 'ellipsis',
                                whiteSpace: 'nowrap',
                              }}
                            >
                              {repo.description}
                            </div>
                          )}
                        </div>

                        <div style={{ flexShrink: 0 }}>
                          {isActive ? (
                            <span className="badge badge-emerald">
                              <Check size={12} /> Active
                            </span>
                          ) : (
                            <button
                              type="button"
                              className="btn btn-sm btn-primary"
                              disabled={demoMode || workerBusy || busy}
                              onClick={() =>
                                handleAddCustom(repo.full_name, repo.default_branch, 'github')
                              }
                            >
                              Select
                            </button>
                          )}
                        </div>
                      </div>
                    )
                  })
                )}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  )
}
