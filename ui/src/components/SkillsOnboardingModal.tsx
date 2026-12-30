import {
  AlertTriangle,
  ArrowRight,
  Check,
  CheckCircle2,
  ExternalLink,
  FileCode2,
  GitPullRequest,
  Loader2,
  MessageSquare,
  RefreshCw,
  Sparkles,
  Wrench,
  X,
} from 'lucide-react'
import { useMemo, useState } from 'react'
import { api } from '../api'
import type {
  OnboardingInterviewExchange,
  OnboardingInterviewTurn,
  PhaseSkillStatus,
  SkillsOnboardPayload,
  SkillsStatusPayload,
} from '../types'

interface SkillsOnboardingModalProps {
  skillsStatus: SkillsStatusPayload | null
  onClose: () => void
  onStatusUpdated: (updated: SkillsStatusPayload) => void
}

type WizardStep = 'inspect' | 'interview' | 'result'

function statusBadgeTone(status: PhaseSkillStatus['status']): string {
  switch (status) {
    case 'ok':
      return 'emerald'
    case 'missing':
    case 'invalid':
      return 'amber'
    default:
      return 'slate'
  }
}

function statusBadgeLabel(status: PhaseSkillStatus['status']): string {
  switch (status) {
    case 'ok':
      return 'Valid'
    case 'missing':
      return 'Missing'
    case 'invalid':
      return 'Invalid'
    case 'disabled':
      return 'Disabled'
    case 'optional_missing':
      return 'Optional'
  }
}

export function SkillsOnboardingModal({
  skillsStatus,
  onClose,
  onStatusUpdated,
}: SkillsOnboardingModalProps) {
  const [step, setStep] = useState<WizardStep>('inspect')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [provider, setProvider] = useState(skillsStatus?.onboard_provider || 'antigravity')
  const [useFrontier, setUseFrontier] = useState(true)
  const [includeAgentsMd, setIncludeAgentsMd] = useState(
    !(skillsStatus?.report.has_agents_md ?? false),
  )
  const [openPr, setOpenPr] = useState(
    !(skillsStatus?.repo_found ?? true) || Boolean(skillsStatus?.auto_onboard_open_pr),
  )
  const [forceRegen, setForceRegen] = useState(false)

  // Grill Me interview state
  const [exchanges, setExchanges] = useState<OnboardingInterviewExchange[]>([])
  const [currentTurn, setCurrentTurn] = useState<OnboardingInterviewTurn | null>(null)
  const [selectedOptionId, setSelectedOptionId] = useState<string | null>(null)
  const [customAnswer, setCustomAnswer] = useState('')

  // Generation & preview state
  const [result, setResult] = useState<SkillsOnboardPayload | null>(null)
  const [previewKey, setPreviewKey] = useState<string>('')

  const report = skillsStatus?.report ?? null
  const missingCount =
    (report?.missing_required.length ?? 0) + (report?.invalid_required.length ?? 0)

  const previewKeys = useMemo(() => {
    if (!result) return []
    const keys: string[] = []
    if (result.generated_agents_md) keys.push('AGENTS.md')
    for (const key of Object.keys(result.generated_skills)) {
      keys.push(key)
    }
    return keys
  }, [result])

  const activePreviewKey = previewKey && previewKeys.includes(previewKey) ? previewKey : previewKeys[0] || ''

  const handleRefresh = async () => {
    setBusy(true)
    setError(null)
    try {
      const fresh = await api.getSkillsStatus()
      onStatusUpdated(fresh)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to inspect repository skills')
    } finally {
      setBusy(false)
    }
  }

  const fetchNextInterviewTurn = async (nextExchanges: OnboardingInterviewExchange[]) => {
    setBusy(true)
    setError(null)
    try {
      const turn = await api.runSkillsInterview({
        exchanges: nextExchanges,
        use_frontier: useFrontier,
        provider,
        max_turns: 5,
      })
      setCurrentTurn(turn)
      setSelectedOptionId(turn.recommended_option_id || turn.options[0]?.id || null)
      setCustomAnswer('')
      setStep('interview')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to run Grill Me interview turn')
    } finally {
      setBusy(false)
    }
  }

  const handleStartInterview = async () => {
    setExchanges([])
    setCurrentTurn(null)
    await fetchNextInterviewTurn([])
  }

  const handleSubmitAnswer = async () => {
    if (!currentTurn) return
    const chosenOpt = currentTurn.options.find((o) => o.id === selectedOptionId)
    const trimmedCustom = customAnswer.trim()
    const finalAnswer = trimmedCustom
      ? chosenOpt
        ? `${chosenOpt.label} — ${trimmedCustom}`
        : trimmedCustom
      : chosenOpt
        ? chosenOpt.description
          ? `${chosenOpt.label}: ${chosenOpt.description}`
          : chosenOpt.label
        : ''
    if (!finalAnswer) {
      setError('Select an option or enter a custom answer before continuing.')
      return
    }
    const nextExchanges: OnboardingInterviewExchange[] = [
      ...exchanges,
      {
        question: currentTurn.question,
        topic: currentTurn.topic,
        why_it_matters: currentTurn.why_it_matters,
        answer: finalAnswer,
        selected_option_id: chosenOpt?.id ?? null,
        options: currentTurn.options,
      },
    ]
    setExchanges(nextExchanges)
    await fetchNextInterviewTurn(nextExchanges)
  }

  const handleGenerate = async (opts?: { dryRun?: boolean; useFrontierOverride?: boolean }) => {
    const dryRun = opts?.dryRun ?? false
    const effFrontier = opts?.useFrontierOverride ?? useFrontier
    setBusy(true)
    setError(null)
    try {
      const res = await api.onboardSkills({
        force: forceRegen,
        use_frontier: effFrontier,
        include_agents_md: includeAgentsMd,
        interview_exchanges: exchanges,
        provider,
        dry_run: dryRun,
        open_pr: !dryRun && openPr,
      })
      setResult(res)
      onStatusUpdated(res.status)
      if (res.generated_agents_md) {
        setPreviewKey('AGENTS.md')
      } else {
        const firstPhase = Object.keys(res.generated_skills)[0] || ''
        setPreviewKey(firstPhase)
      }
      setStep('result')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to generate repository skills')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="modal-backdrop" onClick={onClose} role="dialog" aria-modal="true">
      <div
        className="modal-panel"
        style={{ maxWidth: 860, width: '94vw' }}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="drawer-header">
          <div>
            <h2
              style={{
                margin: 0,
                fontFamily: 'var(--font-display)',
                fontSize: 17,
                display: 'flex',
                alignItems: 'center',
                gap: 8,
              }}
            >
              <Sparkles size={17} />
              Repository Onboarding &amp; Phase Skills
            </h2>
            <p style={{ margin: '3px 0 0', fontSize: 12.5, color: 'var(--text-secondary)' }}>
              {skillsStatus?.repo_full_name || 'Active repository'} · Contract v
              {report?.contract_version || '1.0'} · Gate: {skillsStatus?.gate_mode || 'warn'}
            </p>
          </div>
          <button
            type="button"
            className="btn btn-icon btn-ghost"
            onClick={onClose}
            aria-label="Close onboarding wizard"
          >
            <X size={18} />
          </button>
        </div>

        <div className="inspector-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={step === 'inspect'}
            className={`inspector-tab ${step === 'inspect' ? 'active' : ''}`}
            onClick={() => setStep('inspect')}
          >
            1. Check Skills
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={step === 'interview'}
            className={`inspector-tab ${step === 'interview' ? 'active' : ''}`}
            onClick={() => setStep('interview')}
            disabled={!currentTurn && exchanges.length === 0}
          >
            2. Grill Me ({exchanges.length})
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={step === 'result'}
            className={`inspector-tab ${step === 'result' ? 'active' : ''}`}
            onClick={() => setStep('result')}
            disabled={!result}
          >
            3. Generated Files
          </button>
        </div>

        <div className="modal-body">
          {error && (
            <div className="alert-banner error" style={{ marginBottom: 12 }}>
              {error}
            </div>
          )}

          {step === 'inspect' && report && (
            <>
              <div
                style={{
                  display: 'flex',
                  flexWrap: 'wrap',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 10,
                  marginBottom: 14,
                  padding: '10px 12px',
                  borderRadius: 'var(--radius-sm)',
                  border: '1px solid var(--border-subtle)',
                  background: 'var(--bg-subtle)',
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  {report.ready ? (
                    <span className="badge badge-emerald">
                      <CheckCircle2 size={12} /> Ready
                    </span>
                  ) : (
                    <span className="badge badge-amber">
                      <AlertTriangle size={12} /> {missingCount} missing / invalid
                    </span>
                  )}
                  <span className="badge badge-slate mono">stack: {report.detected_stack}</span>
                  <span className={`badge badge-${report.has_agents_md ? 'emerald' : 'amber'}`}>
                    AGENTS.md: {report.has_agents_md ? report.agents_md_path || 'found' : 'missing'}
                  </span>
                  {report.is_greenfield && (
                    <span className="badge badge-cobalt">Greenfield repo</span>
                  )}
                </div>

                <button
                  type="button"
                  className="btn btn-sm btn-ghost"
                  onClick={() => void handleRefresh()}
                  disabled={busy}
                >
                  <RefreshCw size={13} className={busy ? 'spin' : ''} />
                  Re-check
                </button>
              </div>

              {!skillsStatus?.repo_found && (
                <div className="alert-banner info" style={{ marginBottom: 12 }}>
                  No local git checkout was found for{' '}
                  <span className="mono">{skillsStatus?.repo_full_name}</span>. Complete the Grill
                  Me wizard below and enable <strong>Open Pull Request</strong> to onboard remotely
                  on a branch.
                </div>
              )}

              <div
                style={{
                  border: '1px solid var(--border-subtle)',
                  borderRadius: 'var(--radius-sm)',
                  overflowX: 'auto',
                  marginBottom: 14,
                }}
              >
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12.5 }}>
                  <thead>
                    <tr
                      style={{
                        textAlign: 'left',
                        borderBottom: '1px solid var(--border-subtle)',
                        background: 'var(--bg-subtle)',
                      }}
                    >
                      <th style={{ padding: '8px 10px' }}>Phase</th>
                      <th style={{ padding: '8px 10px' }}>Status</th>
                      <th style={{ padding: '8px 10px' }}>Skill Path</th>
                      <th style={{ padding: '8px 10px', textAlign: 'right' }}>Budget</th>
                      <th style={{ padding: '8px 10px' }}>Notes</th>
                    </tr>
                  </thead>
                  <tbody>
                    {report.phases.map((p) => (
                      <tr
                        key={p.phase}
                        style={{ borderBottom: '1px solid var(--border-subtle)' }}
                      >
                        <td style={{ padding: '7px 10px' }} className="mono">
                          <strong>{p.phase}</strong>
                          {p.required && (
                            <span
                              style={{
                                marginLeft: 6,
                                fontSize: 10.5,
                                color: 'var(--text-muted)',
                              }}
                            >
                              req
                            </span>
                          )}
                        </td>
                        <td style={{ padding: '7px 10px' }}>
                          <span className={`badge badge-${statusBadgeTone(p.status)}`}>
                            {statusBadgeLabel(p.status)}
                          </span>
                        </td>
                        <td
                          style={{
                            padding: '7px 10px',
                            color: 'var(--text-secondary)',
                          }}
                          className="mono"
                        >
                          {p.skill_path || p.expected_path}
                        </td>
                        <td
                          style={{
                            padding: '7px 10px',
                            textAlign: 'right',
                            color: 'var(--text-muted)',
                          }}
                          className="mono"
                        >
                          {p.char_count > 0 ? `${p.char_count}/${p.max_chars}` : `—/${p.max_chars}`}
                        </td>
                        <td
                          style={{
                            padding: '7px 10px',
                            color: p.errors.length > 0 ? 'var(--tone-crimson-fg)' : 'var(--text-muted)',
                          }}
                        >
                          {p.errors.length > 0
                            ? p.errors.join('; ')
                            : p.warnings.length > 0
                              ? p.warnings.join('; ')
                              : p.reason}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <div
                style={{
                  display: 'grid',
                  gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))',
                  gap: 10,
                  padding: '10px 12px',
                  borderRadius: 'var(--radius-sm)',
                  border: '1px solid var(--border-subtle)',
                  background: 'var(--bg-subtle)',
                  marginBottom: 14,
                  fontSize: 12.5,
                }}
              >
                <label style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                  <span style={{ color: 'var(--text-secondary)', fontWeight: 600 }}>
                    Frontier Provider
                  </span>
                  <select
                    className="input"
                    value={provider}
                    onChange={(e) => setProvider(e.target.value)}
                    disabled={busy}
                  >
                    {(skillsStatus?.available_providers || ['antigravity', 'claude', 'codex', 'mock']).map(
                      (prov) => (
                        <option key={prov} value={prov}>
                          {prov}
                        </option>
                      ),
                    )}
                  </select>
                </label>

                <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
                  <input
                    type="checkbox"
                    checked={includeAgentsMd}
                    onChange={(e) => setIncludeAgentsMd(e.target.checked)}
                    disabled={busy}
                  />
                  <span>
                    Generate <strong>AGENTS.md</strong>{' '}
                    {report.has_agents_md ? '(replace existing)' : '(recommended)'}
                  </span>
                </label>

                <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
                  <input
                    type="checkbox"
                    checked={openPr}
                    onChange={(e) => setOpenPr(e.target.checked)}
                    disabled={busy || Boolean(skillsStatus?.demo_mode)}
                  />
                  <span>Open onboarding Pull Request</span>
                </label>

                <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
                  <input
                    type="checkbox"
                    checked={forceRegen}
                    onChange={(e) => setForceRegen(e.target.checked)}
                    disabled={busy}
                  />
                  <span>Regenerate already-valid skills</span>
                </label>
              </div>

              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, justifyContent: 'flex-end' }}>
                <button
                  type="button"
                  className="btn btn-ghost"
                  disabled={busy}
                  onClick={() => {
                    setUseFrontier(false)
                    void handleGenerate({ dryRun: false, useFrontierOverride: false })
                  }}
                >
                  <Wrench size={14} />
                  Scaffold Offline Templates
                </button>
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={busy}
                  onClick={() => {
                    setUseFrontier(true)
                    void handleGenerate({ dryRun: false, useFrontierOverride: true })
                  }}
                >
                  {busy ? <Loader2 size={14} className="spin" /> : <Sparkles size={14} />}
                  Quick Onboard with Frontier
                </button>
                <button
                  id="btn-start-grill-onboard"
                  type="button"
                  className="btn btn-primary"
                  disabled={busy}
                  onClick={() => {
                    setUseFrontier(true)
                    void handleStartInterview()
                  }}
                >
                  {busy ? <Loader2 size={14} className="spin" /> : <MessageSquare size={14} />}
                  Start Grill Me Wizard
                  <ArrowRight size={14} />
                </button>
              </div>
            </>
          )}

          {step === 'interview' && currentTurn && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
              <div
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  flexWrap: 'wrap',
                  gap: 8,
                }}
              >
                <span className="badge badge-cobalt">
                  Grill Me ·{' '}
                  {currentTurn.done
                    ? 'Ready to Generate'
                    : `Question ${currentTurn.turn_number} of ${currentTurn.max_turns}`}
                </span>
                <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                  via {currentTurn.provider}
                  {currentTurn.model ? ` (${currentTurn.model})` : ''}
                </span>
              </div>

              {currentTurn.summary && (
                <p style={{ margin: 0, fontSize: 13, color: 'var(--text-secondary)' }}>
                  {currentTurn.summary}
                </p>
              )}

              {!currentTurn.done ? (
                <>
                  <div
                    style={{
                      padding: 14,
                      borderRadius: 'var(--radius-sm)',
                      border: '1px solid var(--border-strong)',
                      background: 'var(--bg-subtle)',
                    }}
                  >
                    {currentTurn.topic && (
                      <div
                        style={{
                          fontSize: 11.5,
                          fontWeight: 700,
                          textTransform: 'uppercase',
                          color: 'var(--text-muted)',
                          marginBottom: 4,
                        }}
                      >
                        {currentTurn.topic}
                      </div>
                    )}
                    <div style={{ fontSize: 15, fontWeight: 600, marginBottom: 6 }}>
                      {currentTurn.question}
                    </div>
                    {currentTurn.why_it_matters && (
                      <div style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
                        {currentTurn.why_it_matters}
                      </div>
                    )}
                  </div>

                  {currentTurn.options.length > 0 && (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                      {currentTurn.options.map((opt) => {
                        const selected = selectedOptionId === opt.id
                        return (
                          <button
                            key={opt.id}
                            type="button"
                            onClick={() => setSelectedOptionId(opt.id)}
                            style={{
                              textAlign: 'left',
                              padding: '10px 12px',
                              borderRadius: 'var(--radius-sm)',
                              border: `1.5px solid ${
                                selected ? 'var(--accent)' : 'var(--border-subtle)'
                              }`,
                              background: selected ? 'var(--accent-soft, var(--bg-subtle))' : 'transparent',
                              cursor: 'pointer',
                              display: 'flex',
                              justifyContent: 'space-between',
                              alignItems: 'flex-start',
                              gap: 10,
                            }}
                          >
                            <div>
                              <div style={{ fontWeight: 600, fontSize: 13.5 }}>
                                {opt.label}{' '}
                                {opt.recommended && (
                                  <span className="badge badge-emerald" style={{ marginLeft: 6 }}>
                                    Recommended
                                  </span>
                                )}
                              </div>
                              {opt.description && (
                                <div
                                  style={{
                                    fontSize: 12,
                                    color: 'var(--text-secondary)',
                                    marginTop: 3,
                                  }}
                                >
                                  {opt.description}
                                </div>
                              )}
                            </div>
                            {selected && <Check size={16} style={{ flexShrink: 0 }} />}
                          </button>
                        )
                      })}
                    </div>
                  )}

                  <div>
                    <label className="form-label" htmlFor="onboard-custom-answer">
                      Custom note or override (optional)
                    </label>
                    <input
                      id="onboard-custom-answer"
                      type="text"
                      className="input"
                      style={{ width: '100%', marginTop: 4 }}
                      placeholder="Add repo-specific details, stack/framework choices, or custom rules..."
                      value={customAnswer}
                      disabled={busy}
                      onChange={(e) => setCustomAnswer(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && !busy) {
                          e.preventDefault()
                          void handleSubmitAnswer()
                        }
                      }}
                    />
                  </div>
                </>
              ) : (
                <div className="alert-banner info">
                  <CheckCircle2 size={15} />
                  <span>
                    Interview complete! Ready to generate tailored{' '}
                    {includeAgentsMd ? 'AGENTS.md and ' : ''}phase skills using your locked
                    decisions.
                  </span>
                </div>
              )}

              {currentTurn.decisions_locked.length > 0 && (
                <div
                  style={{
                    padding: '10px 12px',
                    borderRadius: 'var(--radius-sm)',
                    border: '1px solid var(--border-subtle)',
                    fontSize: 12,
                  }}
                >
                  <div style={{ fontWeight: 700, marginBottom: 4, color: 'var(--text-secondary)' }}>
                    Locked Decisions ({currentTurn.decisions_locked.length})
                  </div>
                  <ul style={{ margin: 0, paddingLeft: 18, color: 'var(--text-secondary)' }}>
                    {currentTurn.decisions_locked.map((dec, idx) => (
                      <li key={idx}>{dec}</li>
                    ))}
                  </ul>
                </div>
              )}

              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="btn btn-ghost"
                  disabled={busy}
                  onClick={() => setStep('inspect')}
                >
                  Back
                </button>
                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    className="btn btn-secondary"
                    disabled={busy}
                    onClick={() => void handleGenerate({ dryRun: true })}
                  >
                    {busy ? <Loader2 size={14} className="spin" /> : <FileCode2 size={14} />}
                    Preview Skills
                  </button>
                  {!currentTurn.done ? (
                    <button
                      type="button"
                      className="btn btn-primary"
                      disabled={busy}
                      onClick={() => void handleSubmitAnswer()}
                    >
                      {busy ? <Loader2 size={14} className="spin" /> : <ArrowRight size={14} />}
                      Next Question
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="btn btn-primary"
                      disabled={busy}
                      onClick={() => void handleGenerate({ dryRun: false })}
                    >
                      {busy ? (
                        <Loader2 size={14} className="spin" />
                      ) : openPr ? (
                        <GitPullRequest size={14} />
                      ) : (
                        <Sparkles size={14} />
                      )}
                      {openPr ? 'Generate & Open PR' : 'Generate & Save Skills'}
                    </button>
                  )}
                </div>
              </div>
            </div>
          )}

          {step === 'result' && result && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
              <div className="alert-banner info">
                <CheckCircle2 size={15} />
                <span>{result.summary}</span>
              </div>

              {result.pr_url && (
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    padding: '10px 12px',
                    borderRadius: 'var(--radius-sm)',
                    border: '1px solid var(--border-subtle)',
                  }}
                >
                  <span className="mono" style={{ fontSize: 12.5 }}>
                    <GitPullRequest size={14} style={{ verticalAlign: 'middle', marginRight: 6 }} />
                    PR #{result.pr_number} ({result.branch_name})
                  </span>
                  <a
                    href={result.pr_url}
                    target="_blank"
                    rel="noreferrer"
                    className="btn btn-sm btn-primary"
                  >
                    View PR <ExternalLink size={12} />
                  </a>
                </div>
              )}

              {previewKeys.length > 0 && (
                <>
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                    {previewKeys.map((key) => (
                      <button
                        key={key}
                        type="button"
                        className={`btn btn-sm ${
                          activePreviewKey === key ? 'btn-primary' : 'btn-ghost'
                        }`}
                        onClick={() => setPreviewKey(key)}
                      >
                        {key}
                      </button>
                    ))}
                  </div>
                  <pre className="code-block" style={{ maxHeight: 320, overflow: 'auto' }}>
                    {activePreviewKey === 'AGENTS.md'
                      ? result.generated_agents_md
                      : result.generated_skills[activePreviewKey]?.markdown || ''}
                  </pre>
                </>
              )}

              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                <button
                  type="button"
                  className="btn btn-ghost"
                  onClick={() => setStep('inspect')}
                >
                  Back to Status
                </button>
                <div style={{ display: 'flex', gap: 8 }}>
                  {result.dry_run && (
                    <button
                      type="button"
                      className="btn btn-primary"
                      disabled={busy}
                      onClick={() => void handleGenerate({ dryRun: false })}
                    >
                      {busy ? <Loader2 size={14} className="spin" /> : <Check size={14} />}
                      {openPr ? 'Apply & Open PR' : 'Write Files to Repo'}
                    </button>
                  )}
                  <button type="button" className="btn btn-secondary" onClick={onClose}>
                    Done
                  </button>
                </div>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
