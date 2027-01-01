import {
  AlertTriangle,
  ArrowDown,
  ArrowRight,
  CheckCircle2,
  Clock,
  Cpu,
  ExternalLink,
  GitBranch,
  GitMerge,
  GitPullRequest,
  History,
  Loader2,
  Maximize2,
  RotateCcw,
  ShieldAlert,
  Sparkles,
  X,
  XCircle,
} from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { api } from '../api'
import {
  formatProvenanceBadge,
  formatRoleName,
  formatStatusLabel,
  formatTimeShort,
  formatTokens,
  formatUsd,
  statusTone,
} from '../format'
import type {
  IssueLifecyclePayload,
  LifecycleRefinementEvent,
  LifecycleRun,
  LifecycleStep,
  LifecycleTransition,
} from '../types'
import { HumanText } from './HumanText'

export interface IssueLifecycleDiagramProps {
  issueNumber: number
  compact?: boolean
  /** When true, renders a clean 1-card summary with a "View history" button that opens the spacious modal. */
  summaryCardOnly?: boolean
  highlightedRunId?: string | null
  refreshKey?: string | number
  onInspectRun?: (runId: string, eventId?: number | null) => void
  onSelectIssue?: (issueNumber: number) => void
  onLifecycleLoaded?: (data: IssueLifecyclePayload) => void
}

export interface IssueLifecycleModalProps {
  issueNumber: number
  highlightedRunId?: string | null
  refreshKey?: string | number
  onClose: () => void
  onInspectRun?: (runId: string, eventId?: number | null) => void
  onSelectIssue?: (issueNumber: number) => void
}

interface InspectedNode {
  run: LifecycleRun
  step: LifecycleStep
}

function formatSecondsCompact(secs: number): string {
  if (!Number.isFinite(secs) || secs <= 0) return '—'
  const rounded = Math.round(secs)
  if (rounded < 60) return `${rounded}s`
  const mins = Math.floor(rounded / 60)
  const rem = rounded % 60
  if (mins < 60) return `${mins}m ${rem}s`
  const hrs = Math.floor(mins / 60)
  const remMins = mins % 60
  return `${hrs}h ${remMins}m`
}

function stepOutcomeKind(step: LifecycleStep): 'live' | 'pass' | 'warn' | 'fail' | 'blocked' | 'neutral' {
  if (step.is_live || step.decision.toLowerCase() === 'running') return 'live'
  const d = step.decision.toLowerCase()
  if (d === 'request_changes' || d === 'fallback_unblock' || d === 'needs_rescope' || d === 'rescope') {
    return 'warn'
  }
  if (d === 'fail' || d === 'reject' || d === 'error') return 'fail'
  if (d === 'blocked') return 'blocked'
  if (d === 'pass' || d === 'approve' || d === 'accept' || d === 'proceed' || d === 'completed') {
    return 'pass'
  }
  return 'neutral'
}

function shortStageLabel(step: LifecycleStep): string {
  const key = step.effective_role || step.stage || step.role
  const map: Record<string, string> = {
    workspace_prep: 'Prep',
    spec: 'Spec',
    plan: 'Plan',
    build: 'Build',
    fallback_unblock: 'Assist',
    test: 'Test',
    code_review: 'Code Rev',
    security_review: 'Sec Rev',
    adversarial_security: 'Security',
    adversarial_security_review: 'Security',
    ux_ui_review: 'UX Rev',
    accept: 'Accept',
    publish: 'Publish',
    merge: 'Merge',
    rescoper: 'Breakdown',
    block_resolver: 'Resolve',
  }
  return map[key] || formatRoleName(key)
}

function tierBadgeMeta(step: LifecycleStep): { label: string; kind: 'frontier-amber' | 'frontier-cobalt' | 'deterministic' | 'local' } {
  const eff = step.effective_role || step.stage
  if (step.tier === 'frontier') {
    if (eff === 'fallback_unblock') return { label: 'Assist', kind: 'frontier-amber' }
    if (eff === 'block_resolver') return { label: 'Resolve', kind: 'frontier-amber' }
    if (eff === 'adversarial_security' || eff === 'adversarial_security_review') {
      return { label: 'Security', kind: 'frontier-amber' }
    }
    if (eff === 'merge') return { label: 'Merge', kind: 'frontier-cobalt' }
    if (eff === 'rescoper') return { label: 'Breakdown', kind: 'frontier-cobalt' }
    return { label: 'Frontier', kind: 'frontier-cobalt' }
  }
  if (step.tier === 'deterministic') {
    return { label: 'Auto', kind: 'deterministic' }
  }
  return { label: 'Local', kind: 'local' }
}

function runRoleLabel(run: LifecycleRun): string {
  if (run.is_live) return run.is_rework ? 'Live Rework' : 'Live Run'
  if (run.run_id.startsWith('resolve-') || (run.steps.length > 0 && run.steps.every((s) => s.stage === 'block_resolver'))) {
    return 'Block Resolver'
  }
  if (run.run_id.startsWith('uat-') || (run.steps.length > 0 && run.steps.every((s) => s.stage === 'merge'))) {
    return 'Merge Gate'
  }
  if (run.is_rework) return 'Rework'
  return run.run_index === 1 ? 'Initial' : 'Retry'
}

function pickDefaultInspected(lifecycle: IssueLifecyclePayload | null): InspectedNode | null {
  if (!lifecycle || lifecycle.runs.length === 0) return null
  // Prefer a live step, otherwise the most recent loopback/rejection step, otherwise the final step.
  for (let i = lifecycle.runs.length - 1; i >= 0; i--) {
    const run = lifecycle.runs[i]
    for (let j = run.steps.length - 1; j >= 0; j--) {
      if (run.steps[j].is_live) return { run, step: run.steps[j] }
    }
  }
  for (let i = lifecycle.runs.length - 1; i >= 0; i--) {
    const run = lifecycle.runs[i]
    for (let j = run.steps.length - 1; j >= 0; j--) {
      if (run.steps[j].triggered_loopback) return { run, step: run.steps[j] }
    }
  }
  for (let i = lifecycle.runs.length - 1; i >= 0; i--) {
    const run = lifecycle.runs[i]
    if (run.steps.length > 0) {
      return { run, step: run.steps[run.steps.length - 1] }
    }
  }
  return null
}

function groupStepsByCycle(steps: LifecycleStep[]): { cycle: number; steps: LifecycleStep[] }[] {
  const groups: { cycle: number; steps: LifecycleStep[] }[] = []
  for (const step of steps) {
    const cycleNum = step.attempt_cycle || 1
    const last = groups[groups.length - 1]
    if (last && last.cycle === cycleNum) {
      last.steps.push(step)
    } else {
      groups.push({ cycle: cycleNum, steps: [step] })
    }
  }
  return groups
}

function OutcomeIcon({ kind, size = 13 }: { kind: ReturnType<typeof stepOutcomeKind>; size?: number }) {
  if (kind === 'live') return <Loader2 size={size} className="spin" />
  if (kind === 'pass') return <CheckCircle2 size={size} />
  if (kind === 'warn') return <AlertTriangle size={size} />
  if (kind === 'fail') return <XCircle size={size} />
  if (kind === 'blocked') return <ShieldAlert size={size} />
  return <Cpu size={size} />
}

interface DiagramBodyProps {
  lifecycle: IssueLifecyclePayload
  compact: boolean
  highlightedRunId?: string | null
  inspected: InspectedNode | null
  onHoverNode: (node: InspectedNode) => void
  onInspectRun?: (runId: string, eventId?: number | null) => void
  onSelectIssue?: (issueNumber: number) => void
  onExpand?: () => void
}

function LifecycleDiagramBody({
  lifecycle,
  compact,
  highlightedRunId,
  inspected,
  onHoverNode,
  onInspectRun,
  onSelectIssue,
  onExpand,
}: DiagramBodyProps) {
  const [collapseOldCycles, setCollapseOldCycles] = useState(false)

  const transitionByTarget = useMemo(() => {
    const map = new Map<string, LifecycleTransition>()
    for (const tr of lifecycle.transitions) {
      map.set(`${tr.from_type}:${tr.to_id}`, tr)
    }
    return map
  }, [lifecycle.transitions])

  const refinementTransition = useMemo(
    () => lifecycle.transitions.find((t) => t.from_type === 'refinement') ?? null,
    [lifecycle.transitions],
  )

  const prov = lifecycle.provenance
  const provBadge = formatProvenanceBadge(prov.badge)
  const advSecCalls = prov.frontier_calls_by_purpose?.adversarial_security ?? 0
  const hasFrontier =
    prov.frontier_calls > 0 ||
    prov.used_fallback_unblock ||
    prov.used_adversarial_security ||
    prov.used_frontier_merge

  const prPillTone =
    lifecycle.pr_state === 'merged'
      ? 'sage'
      : lifecycle.pr_state === 'open'
        ? 'teal'
        : 'slate'
  const prPillLabel =
    lifecycle.pr_state === 'merged'
      ? 'Merged'
      : lifecycle.pr_state === 'open'
        ? 'Open'
        : lifecycle.pr_state === 'closed'
          ? 'Closed'
          : ''

  return (
    <div className={`lifecycle-root ${compact ? 'is-compact' : 'is-expanded'}`}>
      {/* Calm 4-Tile Summary Strip */}
      <div className="lifecycle-kpi-grid" id="issue-lifecycle-summary">
        <div className="lifecycle-kpi-tile">
          <span className="lifecycle-kpi-label">Status</span>
          <div className="lifecycle-kpi-value-row">
            {lifecycle.has_live_run ? (
              <span className="badge badge-cobalt">
                <Loader2 size={11} className="spin" />
                Live
              </span>
            ) : (
              <span
                className={`badge badge-${statusTone(
                  lifecycle.issue_state === 'closed'
                    ? 'done'
                    : lifecycle.status_label || 'slate',
                )}`}
              >
                {lifecycle.issue_state === 'closed' && !lifecycle.status_label
                  ? 'Closed'
                  : formatStatusLabel(lifecycle.status_label)}
              </span>
            )}

            {lifecycle.pr_number != null &&
              (lifecycle.pr_url ? (
                <a
                  href={lifecycle.pr_url}
                  target="_blank"
                  rel="noreferrer"
                  className={`badge badge-${prPillTone} mono lifecycle-pr-link`}
                  title={`Open PR #${lifecycle.pr_number} on GitHub`}
                >
                  {lifecycle.pr_state === 'merged' ? (
                    <GitMerge size={11} />
                  ) : (
                    <GitPullRequest size={11} />
                  )}
                  #{lifecycle.pr_number}
                  {prPillLabel ? ` · ${prPillLabel}` : ''}
                  <ExternalLink size={10} />
                </a>
              ) : (
                <span className={`badge badge-${prPillTone} mono`}>
                  #{lifecycle.pr_number}
                </span>
              ))}
          </div>
        </div>

        <div className="lifecycle-kpi-tile">
          <span className="lifecycle-kpi-label">Runs &amp; rework</span>
          <div className="lifecycle-kpi-value mono">
            {lifecycle.total_runs} {lifecycle.total_runs === 1 ? 'run' : 'runs'}
            <span className="lifecycle-kpi-sub">
              · {lifecycle.total_rework_cycles} rework
            </span>
          </div>
        </div>

        <div className="lifecycle-kpi-tile">
          <span className="lifecycle-kpi-label">Execution mix</span>
          <div className="lifecycle-kpi-value-row">
            <span
              className={`badge badge-${provBadge.tone}`}
              title={`${provBadge.description} · Local ${prov.local_share_pct.toFixed(0)}% / Frontier ${prov.frontier_share_pct.toFixed(0)}%`}
            >
              {hasFrontier && <Sparkles size={11} />}
              {hasFrontier
                ? `${prov.local_share_pct.toFixed(0)}% Local · ${prov.frontier_share_pct.toFixed(0)}% Frontier`
                : '100% Local'}
            </span>
            {(prov.used_adversarial_security || advSecCalls > 0) && (
              <span className="badge badge-ochre mono">
                <ShieldAlert size={10} />×{Math.max(1, advSecCalls)}
              </span>
            )}
          </div>
        </div>

        <div className="lifecycle-kpi-tile">
          <span className="lifecycle-kpi-label">Tokens &amp; time</span>
          <div className="lifecycle-kpi-value mono">
            {formatTokens(lifecycle.usage.uncached_tokens)}
            <span className="lifecycle-kpi-sub">
              · <Clock size={11} style={{ verticalAlign: '-1px' }} />{' '}
              {formatSecondsCompact(lifecycle.total_duration_seconds)}
              {lifecycle.usage.estimated_cost_usd > 0
                ? ` · ${formatUsd(lifecycle.usage.estimated_cost_usd)}`
                : ''}
            </span>
          </div>
        </div>
      </div>

      {onExpand && (
        <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
          <button
            type="button"
            className="btn btn-sm btn-ghost lifecycle-expand-btn"
            onClick={onExpand}
            title="Open full history in modal"
            id="btn-expand-lifecycle"
          >
            <Maximize2 size={13} />
            <span>Open in modal</span>
          </button>
        </div>
      )}

      {/* Parent Story Origin Chip */}
      {lifecycle.rescope_lineage?.split_from != null && (
        <div className="lifecycle-lineage-bar">
          <GitBranch size={13} color="var(--tone-teal-fg)" />
          <span>Implementation task for parent story</span>
          {onSelectIssue ? (
            <button
              type="button"
              className="link-btn mono"
              style={{ fontWeight: 700 }}
              onClick={() => onSelectIssue(lifecycle.rescope_lineage!.split_from!)}
            >
              #{lifecycle.rescope_lineage.split_from}
              {lifecycle.rescope_lineage.split_from_title
                ? ` ${lifecycle.rescope_lineage.split_from_title}`
                : ''}
            </button>
          ) : (
            <span className="mono" style={{ fontWeight: 700 }}>
              #{lifecycle.rescope_lineage.split_from}
            </span>
          )}
        </div>
      )}

      {/* Pre-Run Refinement Studio Event Node(s) */}
      {lifecycle.refinement_events.length > 0 && (
        <div className="lifecycle-refinement-group">
          {lifecycle.refinement_events.map((g: LifecycleRefinementEvent) => (
            <div key={g.session_id} className="lifecycle-refinement-card">
              <div className="lifecycle-refinement-head">
                <div style={{ display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
                  <span className="badge badge-teal">
                    <Sparkles size={11} />
                    Refinement · {g.mode}
                  </span>
                  <strong style={{ fontSize: 12.5 }}>{g.title}</strong>
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                  <span className="badge badge-cobalt mono">
                    {g.provider}/{g.model}
                  </span>
                  <span className={`badge badge-${g.stage === 'published' ? 'emerald' : 'slate'}`}>
                    {g.stage}
                  </span>
                </div>
              </div>
              <div className="lifecycle-refinement-summary">{g.summary}</div>
            </div>
          ))}

          {refinementTransition && (
            <TransitionEdge transition={refinementTransition} />
          )}
        </div>
      )}

      {/* Empty Runs State */}
      {lifecycle.runs.length === 0 && (
        <div className="lifecycle-empty">
          <History size={15} />
          <span>No autonomous runs recorded yet for #{lifecycle.issue_number}.</span>
        </div>
      )}

      {/* Chronological Run Swimlanes + Cross-Run Transition Edges */}
      <div className="lifecycle-swimlanes">
        {lifecycle.runs.map((run, idx) => {
          const incomingTransition =
            idx > 0 ? transitionByTarget.get(`run:${run.run_id}`) ?? null : null
          const cycleGroups = groupStepsByCycle(run.steps)
          const hasManyCycles = cycleGroups.length > 3
          const visibleCycles =
            hasManyCycles && collapseOldCycles
              ? [cycleGroups[0], cycleGroups[cycleGroups.length - 1]]
              : cycleGroups
          const hiddenCycleCount = cycleGroups.length - visibleCycles.length

          const isHighlighted = highlightedRunId != null && highlightedRunId === run.run_id

          // Show a terminal Publish PR pill when the run opened/updated a PR after Accept
          // and does not already include an explicit publish role_event.
          const hasExplicitPublish = run.steps.some((s) => s.stage === 'publish')
          const acceptIdx = run.steps.findIndex(
            (s) => s.stage === 'accept' && s.decision.toLowerCase() === 'accept',
          )
          const showSyntheticPublish =
            run.pr_number != null && !hasExplicitPublish && acceptIdx >= 0

          // Count per-stage occurrences within the run so repeated stages get a compact ×N badge.
          const stageVisitCounter = new Map<string, number>()

          return (
            <div key={run.run_id} className="lifecycle-run-block">
              {incomingTransition && <TransitionEdge transition={incomingTransition} />}

              <div
                className={`lifecycle-swimlane ${run.is_live ? 'is-live' : ''} ${
                  isHighlighted ? 'is-highlighted' : ''
                }`}
                id={`lifecycle-run-${run.run_id}`}
              >
                {/* Swimlane Header */}
                <div className="lifecycle-swimlane-head">
                  <div className="lifecycle-swimlane-title-group">
                    <span className="lifecycle-run-index mono">
                      Run #{run.run_index}
                    </span>
                    <span
                      className={`badge badge-${
                        run.is_live
                          ? 'cobalt'
                          : run.is_rework
                            ? 'amber'
                            : 'slate'
                      }`}
                    >
                      {run.is_live && <Loader2 size={10} className="spin" />}
                      {runRoleLabel(run)}
                    </span>
                    <span className={`badge badge-${statusTone(run.final_status)}`}>
                      {formatStatusLabel(run.final_status)}
                    </span>
                    {run.rework_cycles > 0 && (
                      <span
                        className="badge badge-amber mono"
                        title="Internal rework cycles in this run"
                      >
                        <RotateCcw size={10} />
                        {run.rework_cycles} rework
                      </span>
                    )}
                    {run.provenance.used_fallback_unblock && (
                      <span className="badge badge-amber">
                        <Sparkles size={10} />
                        Unblocked
                      </span>
                    )}
                  </div>

                  <div className="lifecycle-swimlane-meta mono">
                    <span>
                      {formatTokens(run.usage.uncached_tokens)} tok ·{' '}
                      {formatSecondsCompact(run.duration_seconds)}
                    </span>
                    {onInspectRun && !run.is_live && (
                      <button
                        type="button"
                        className="btn btn-sm btn-ghost lifecycle-inspect-run-btn"
                        onClick={() => onInspectRun(run.run_id, null)}
                        title={`Inspect ${run.run_id} in Run History`}
                      >
                        Open run
                      </button>
                    )}
                  </div>
                </div>

                {/* Live iteration summary & action subtitle */}
                {run.is_live && run.iteration_summary && (
                  <div className="lifecycle-live-summary" title={run.iteration_summary}>
                    {run.iteration_summary}
                  </div>
                )}
                {run.is_live && run.current_action && (
                  <div className="lifecycle-live-action mono">
                    <Loader2 size={12} className="spin" />
                    <span>{run.current_action}</span>
                  </div>
                )}

                {/* Stage Pipeline Cycles */}
                {run.steps.length === 0 ? (
                  <div className="lifecycle-no-steps">
                    {run.is_live
                      ? 'Initializing run workspace...'
                      : 'No stage events recorded for this run.'}
                  </div>
                ) : (
                  <div className="lifecycle-cycles-wrap">
                    {hasManyCycles && (
                      <div className="lifecycle-cycles-toggle-row">
                        <button
                          type="button"
                          className="link-btn mono"
                          style={{ fontSize: 11.5 }}
                          onClick={() => setCollapseOldCycles((prev) => !prev)}
                        >
                          {collapseOldCycles
                            ? `Show ${hiddenCycleCount} intermediate rework ${hiddenCycleCount === 1 ? 'cycle' : 'cycles'}`
                            : `Collapse ${cycleGroups.length - 2} intermediate cycles`}
                        </button>
                      </div>
                    )}

                    {visibleCycles.map((group, gIdx) => {
                      const loopbackStep = [...group.steps]
                        .reverse()
                        .find((s) => s.triggered_loopback && s.stage !== 'merge')
                      const hasNextCycle = gIdx < visibleCycles.length - 1
                      const isLastCycle = group.cycle === cycleGroups[cycleGroups.length - 1].cycle

                      return (
                        <div key={group.cycle} className="lifecycle-cycle-group">
                          {hasManyCycles && collapseOldCycles && gIdx === 1 && (
                            <div className="lifecycle-collapsed-pill mono">
                              <RotateCcw size={11} />
                              <span>
                                {hiddenCycleCount} intermediate rework{' '}
                                {hiddenCycleCount === 1 ? 'cycle' : 'cycles'} hidden
                              </span>
                            </div>
                          )}

                          <div className="lifecycle-cycle-row">
                            {cycleGroups.length > 1 && (
                              <span
                                className={`lifecycle-cycle-tag mono ${
                                  group.cycle > 1 ? 'is-rework' : ''
                                }`}
                                title={
                                  group.cycle === 1
                                    ? 'Initial attempt inside this run'
                                    : `Internal rework cycle #${group.cycle - 1}`
                                }
                              >
                                {group.cycle === 1 ? 'Pass 1' : `Loop ×${group.cycle}`}
                              </span>
                            )}

                            <div className="lifecycle-stage-track">
                              {group.steps.map((step, sIdx) => {
                                const outcome = stepOutcomeKind(step)
                                const tierMeta = tierBadgeMeta(step)
                                const stageKey = step.effective_role || step.stage
                                const visitCount = (stageVisitCounter.get(stageKey) ?? 0) + 1
                                stageVisitCounter.set(stageKey, visitCount)

                                const isSelected =
                                  inspected?.run.run_id === run.run_id &&
                                  inspected.step.iteration === step.iteration &&
                                  inspected.step.stage === step.stage

                                const insertPublishAfter =
                                  showSyntheticPublish &&
                                  isLastCycle &&
                                  step.stage === 'accept' &&
                                  step.decision.toLowerCase() === 'accept'

                                return (
                                  <div
                                    key={`${run.run_id}-${step.iteration}-${sIdx}`}
                                    className="lifecycle-node-segment"
                                  >
                                    {sIdx > 0 && (
                                      <span className="lifecycle-arrow" aria-hidden="true">
                                        <ArrowRight size={13} />
                                      </span>
                                    )}

                                    <button
                                      type="button"
                                      className={`lifecycle-stage-pill outcome-${outcome} tier-${tierMeta.kind} ${
                                        isSelected ? 'is-selected' : ''
                                      }`}
                                      onClick={() => onHoverNode({ run, step })}
                                      title={`${formatRoleName(step.effective_role || step.role)} — ${step.decision} (${step.model || step.tier}) · Click to inspect details`}
                                    >
                                      <span className="lifecycle-node-icon">
                                        <OutcomeIcon kind={outcome} size={12} />
                                      </span>
                                      <span className="lifecycle-node-label">
                                        {shortStageLabel(step)}
                                      </span>
                                      {step.tier === 'frontier' && (
                                        <Sparkles
                                          size={10}
                                          className="lifecycle-frontier-spark"
                                          aria-label="Frontier model"
                                        />
                                      )}
                                      {visitCount > 1 && (
                                        <span className="lifecycle-visit-badge mono">
                                          ×{visitCount}
                                        </span>
                                      )}
                                    </button>

                                    {insertPublishAfter && (
                                      <>
                                        <span className="lifecycle-arrow" aria-hidden="true">
                                          <ArrowRight size={13} />
                                        </span>
                                        <span
                                          className="lifecycle-stage-pill outcome-pass is-static"
                                          title={`Opened / updated PR #${run.pr_number}`}
                                        >
                                          <GitPullRequest size={12} />
                                          <span>PR #{run.pr_number}</span>
                                        </span>
                                      </>
                                    )}
                                  </div>
                                )
                              })}
                            </div>
                          </div>

                          {loopbackStep && hasNextCycle && (
                            <div className="lifecycle-loop-note mono">
                              <RotateCcw size={11} />
                              <span>
                                {formatRoleName(loopbackStep.effective_role)} ({loopbackStep.decision}) →{' '}
                                {formatRoleName(loopbackStep.loopback_target || 'build')}
                              </span>
                            </div>
                          )}
                        </div>
                      )
                    })}
                  </div>
                )}

                {/* Run terminal reason strip for failures / escalations / blocks */}
                {run.reason &&
                  !run.is_live &&
                  (run.final_status === 'status:needs-human' ||
                    run.final_status === 'status:blocked' ||
                    (idx === lifecycle.runs.length - 1 &&
                      run.final_status === 'status:changes-requested')) && (
                    <div
                      className={`lifecycle-run-reason ${
                        run.final_status === 'status:needs-human'
                          ? 'tone-crimson'
                          : run.final_status === 'status:blocked'
                            ? 'tone-ochre'
                            : 'tone-amber'
                      }`}
                    >
                      <HumanText
                        text={run.reason}
                        kind="run_reason"
                        variant="compact"
                        context={`Run #${run.run_index} (${run.final_status})`}
                      />
                    </div>
                  )}
              </div>
            </div>
          )
        })}
      </div>

      {/* Linked Implementation Tasks Footer */}
      {lifecycle.rescope_lineage &&
        lifecycle.rescope_lineage.superseded_by_issues.length > 0 && (() => {
          const children = lifecycle.rescope_lineage.superseded_by_issues
          const doneCount = children.filter((c) => c.state === 'closed').length
          const isLegacySuperseded =
            lifecycle.issue_state === 'closed' &&
            lifecycle.status_label !== 'status:done' &&
            lifecycle.status_label !== 'status:tracking'
          return (
            <div
              className={`lifecycle-lineage-bar${isLegacySuperseded ? ' is-superseded' : ''}`}
            >
              <GitBranch
                size={13}
                color={isLegacySuperseded ? 'var(--tone-amber-fg)' : 'var(--tone-teal-fg)'}
              />
              <span>
                {isLegacySuperseded
                  ? 'Split into tasks:'
                  : `Implementation tasks (${doneCount}/${children.length} done):`}
              </span>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                {children.map((child) => {
                  const isDone =
                    child.state === 'closed' || child.status_label === 'status:done'
                  const tone = isDone
                    ? 'emerald'
                    : child.status_label === 'status:in-progress'
                      ? 'cobalt'
                      : child.status_label === 'status:changes-requested'
                        ? 'amber'
                        : child.status_label === 'status:ready-for-merge' ||
                            child.status_label === 'status:ready-for-uat'
                          ? 'teal'
                          : child.status_label === 'status:blocked'
                            ? 'ochre'
                            : child.status_label === 'status:needs-human'
                              ? 'crimson'
                              : 'slate'
                  const statusText = isDone
                    ? 'Done'
                    : child.status_label
                      ? formatStatusLabel(child.status_label)
                      : 'Queued'
                  return onSelectIssue ? (
                    <button
                      key={child.number}
                      type="button"
                      className={`btn btn-sm lifecycle-task-pill tone-${tone}`}
                      onClick={() => onSelectIssue(child.number)}
                      title={`#${child.number}: ${child.title} (${statusText})`}
                    >
                      {isDone ? (
                        <span className="lifecycle-task-check">✓</span>
                      ) : (
                        <span className={`lifecycle-task-dot tone-${tone}`} />
                      )}
                      <span className="mono">#{child.number}</span>
                      <span>
                        {child.title.slice(0, 32)}
                        {child.title.length > 32 ? '…' : ''}
                      </span>
                    </button>
                  ) : (
                    <span key={child.number} className={`badge badge-${tone} mono`}>
                      {isDone ? '✓ ' : ''}#{child.number} {child.title}
                    </span>
                  )
                })}
              </div>
            </div>
          )
        })()}

      {/* Interactive Node Detail Bar */}
      {inspected && (
        <div className="lifecycle-inspector-bar" id="lifecycle-node-inspector">
          <div className="lifecycle-inspector-head">
            <div style={{ display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
              <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                Run #{inspected.run.run_index} · Step #{inspected.step.iteration}
              </span>
              <strong style={{ fontSize: 12.5 }}>
                {formatRoleName(inspected.step.effective_role || inspected.step.role)}
              </strong>
              <span className={`badge badge-${statusTone(inspected.step.decision)}`}>
                {inspected.step.decision}
              </span>
              <span
                className={`badge badge-${
                  inspected.step.tier === 'frontier'
                    ? inspected.step.effective_role === 'fallback_unblock'
                      ? 'amber'
                      : inspected.step.effective_role === 'adversarial_security'
                        ? 'ochre'
                        : 'cobalt'
                    : inspected.step.tier === 'deterministic'
                      ? 'slate'
                      : 'emerald'
                }`}
              >
                {inspected.step.tier === 'frontier' && <Sparkles size={10} />}
                {inspected.step.tier === 'frontier'
                  ? inspected.step.effective_role === 'adversarial_security'
                    ? 'Frontier · Security'
                    : 'Frontier'
                  : inspected.step.tier === 'deterministic'
                    ? 'Automated'
                    : 'Local'}
              </span>
              {inspected.step.triggered_loopback && inspected.step.loopback_target && (
                <span className="badge badge-amber mono">
                  <RotateCcw size={10} />→ {formatRoleName(inspected.step.loopback_target)}
                </span>
              )}
            </div>

            <div className="lifecycle-inspector-meta mono">
              {inspected.step.model && <span>{inspected.step.model}</span>}
              <span>
                {formatTokens(inspected.step.uncached_tokens)} tok ·{' '}
                {formatUsd(inspected.step.estimated_cost_usd)}
              </span>
              {inspected.step.created_at && (
                <span>{formatTimeShort(inspected.step.created_at)}</span>
              )}
            </div>
          </div>

          <div className="lifecycle-inspector-summary-row">
            <div className="lifecycle-inspector-summary">
              {inspected.step.summary ? (
                <HumanText
                  text={inspected.step.summary}
                  kind="stage_output"
                  variant="compact"
                  context={`${formatRoleName(inspected.step.effective_role || inspected.step.role)} stage`}
                />
              ) : (
                'No summary recorded for this stage.'
              )}
            </div>
            {onInspectRun && !inspected.step.is_live && (
              <button
                type="button"
                className="btn btn-sm lifecycle-open-event-btn"
                onClick={() => onInspectRun(inspected.run.run_id, inspected.step.event_id)}
              >
                <span>Open transcript</span>
                <ArrowRight size={12} />
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  )
}

function TransitionEdge({ transition }: { transition: LifecycleTransition }) {
  return (
    <div className={`lifecycle-transition tone-${transition.tone || 'slate'}`}>
      <div className="lifecycle-transition-rail" aria-hidden="true">
        <span className="lifecycle-transition-line" />
        <ArrowDown size={13} />
      </div>
      <div className="lifecycle-transition-card">
        <div className="lifecycle-transition-label">{transition.label}</div>
        {transition.reason && (
          <div className="lifecycle-transition-reason">
            <HumanText
              text={transition.reason}
              kind="run_reason"
              variant="compact"
              context={transition.label}
            />
          </div>
        )}
      </div>
    </div>
  )
}

export function IssueLifecycleModal({
  issueNumber,
  highlightedRunId = null,
  refreshKey,
  onClose,
  onInspectRun,
  onSelectIssue,
}: IssueLifecycleModalProps) {
  const [lifecycle, setLifecycle] = useState<IssueLifecyclePayload | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [inspected, setInspected] = useState<InspectedNode | null>(null)

  useEffect(() => {
    let active = true
    api
      .getIssueLifecycle(issueNumber)
      .then((data) => {
        if (!active) return
        setError(null)
        setLifecycle(data)
        setInspected((prev) => {
          if (prev && prev.run.run_id && data.runs.some((r) => r.run_id === prev.run.run_id)) {
            const matchedRun = data.runs.find((r) => r.run_id === prev.run.run_id)
            const matchedStep = matchedRun?.steps.find(
              (s) => s.iteration === prev.step.iteration && s.stage === prev.step.stage,
            )
            if (matchedRun && matchedStep) return { run: matchedRun, step: matchedStep }
          }
          return pickDefaultInspected(data)
        })
      })
      .catch((err: Error) => {
        if (!active) return
        setError(err.message)
      })
    return () => {
      active = false
    }
  }, [issueNumber, refreshKey])

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown, true)
    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [onClose])

  const loading = !error && (lifecycle === null || lifecycle.issue_number !== issueNumber)

  return (
    <div
      className="modal-backdrop lifecycle-modal-backdrop"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-label={`Issue #${issueNumber} history`}
    >
      <div className="lifecycle-modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div style={{ minWidth: 0 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4 }}>
              <History size={14} color="var(--tone-cobalt-fg)" />
              <span className="mono" style={{ fontWeight: 700, color: 'var(--text-secondary)' }}>
                #{issueNumber}
              </span>
              {lifecycle?.target_repo && (
                <span className="badge badge-slate mono">{lifecycle.target_repo}</span>
              )}
            </div>
            <h2 className="modal-title" style={{ margin: 0, lineHeight: 1.3 }}>
              {lifecycle?.issue_title || `Issue #${issueNumber}`} — History
            </h2>
          </div>
          <button
            type="button"
            className="btn btn-icon btn-ghost"
            onClick={onClose}
            aria-label="Close issue history"
          >
            <X size={18} />
          </button>
        </div>
        <div className="lifecycle-modal-body">
          {loading ? (
            <div className="lifecycle-loading">
              <Loader2 size={15} className="spin" />
              <span>Loading issue history...</span>
            </div>
          ) : error ? (
            <div className="alert-banner error">{error}</div>
          ) : lifecycle ? (
            <LifecycleDiagramBody
              lifecycle={lifecycle}
              compact={false}
              highlightedRunId={highlightedRunId}
              inspected={inspected}
              onHoverNode={setInspected}
              onInspectRun={
                onInspectRun
                  ? (runId, eventId) => {
                      onClose()
                      onInspectRun(runId, eventId)
                    }
                  : undefined
              }
              onSelectIssue={
                onSelectIssue
                  ? (num) => {
                      onClose()
                      onSelectIssue(num)
                    }
                  : undefined
              }
            />
          ) : null}
        </div>
      </div>
    </div>
  )
}

export function IssueLifecycleDiagram({
  issueNumber,
  compact = false,
  summaryCardOnly = false,
  highlightedRunId = null,
  refreshKey,
  onInspectRun,
  onSelectIssue,
  onLifecycleLoaded,
}: IssueLifecycleDiagramProps) {
  const [lifecycle, setLifecycle] = useState<IssueLifecyclePayload | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [inspected, setInspected] = useState<InspectedNode | null>(null)
  const [expandedOpen, setExpandedOpen] = useState(false)
  const onLoadedRef = useMemo(() => ({ current: onLifecycleLoaded }), [onLifecycleLoaded])

  useEffect(() => {
    let active = true
    api
      .getIssueLifecycle(issueNumber)
      .then((data) => {
        if (!active) return
        setError(null)
        setLifecycle(data)
        setInspected((prev) => {
          if (prev && prev.run.run_id && data.runs.some((r) => r.run_id === prev.run.run_id)) {
            const matchedRun = data.runs.find((r) => r.run_id === prev.run.run_id)
            const matchedStep = matchedRun?.steps.find(
              (s) => s.iteration === prev.step.iteration && s.stage === prev.step.stage,
            )
            if (matchedRun && matchedStep) return { run: matchedRun, step: matchedStep }
          }
          return pickDefaultInspected(data)
        })
        onLoadedRef.current?.(data)
      })
      .catch((err: Error) => {
        if (!active) return
        setError(err.message)
      })

    return () => {
      active = false
    }
  }, [issueNumber, refreshKey, onLoadedRef])

  const loading = !error && (lifecycle === null || lifecycle.issue_number !== issueNumber)

  if (loading) {
    return (
      <div className="lifecycle-loading">
        <Loader2 size={14} className="spin" />
        <span>Loading issue history...</span>
      </div>
    )
  }

  if (error) {
    return <div className="alert-banner error">{error}</div>
  }

  if (!lifecycle) return null

  if (summaryCardOnly) {
    const children = lifecycle.rescope_lineage?.superseded_by_issues ?? []
    const doneChildren = children.filter((c) => c.state === 'closed').length
    const splitFrom = lifecycle.rescope_lineage?.split_from ?? null
    const splitFromTitle = lifecycle.rescope_lineage?.split_from_title ?? null
    return (
      <>
        <div className="lifecycle-summary-card">
          <div className="lifecycle-summary-card-top">
            <div style={{ display: 'flex', flexDirection: 'column', gap: 4, minWidth: 0 }}>
              <div className="mono" style={{ fontSize: 12.5, color: 'var(--text-primary)' }}>
                <strong>{lifecycle.total_runs}</strong>{' '}
                {lifecycle.total_runs === 1 ? 'run' : 'runs'} ·{' '}
                <strong>{lifecycle.total_rework_cycles}</strong> rework ·{' '}
                {formatTokens(lifecycle.usage.uncached_tokens)} tok ·{' '}
                {formatSecondsCompact(lifecycle.total_duration_seconds)}
              </div>
              {splitFrom != null && (
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                    fontSize: 12,
                    color: 'var(--text-secondary)',
                    flexWrap: 'wrap',
                  }}
                >
                  <GitBranch size={12} color="var(--tone-teal-fg)" />
                  <span>Task for parent</span>
                  {onSelectIssue ? (
                    <button
                      type="button"
                      className="link-btn mono"
                      style={{ fontWeight: 600 }}
                      onClick={() => onSelectIssue(splitFrom)}
                    >
                      #{splitFrom}
                      {splitFromTitle
                        ? ` ${splitFromTitle.slice(0, 42)}${splitFromTitle.length > 42 ? '…' : ''}`
                        : ''}
                    </button>
                  ) : (
                    <span className="mono">#{splitFrom}</span>
                  )}
                </div>
              )}
            </div>
            <button
              type="button"
              className="btn btn-sm"
              id="btn-expand-lifecycle"
              onClick={() => setExpandedOpen(true)}
            >
              <History size={13} />
              <span>View history</span>
            </button>
          </div>

          {children.length > 0 && (
            <div className="lifecycle-summary-tasks">
              <span style={{ fontSize: 11.5, color: 'var(--text-secondary)', fontWeight: 600 }}>
                Implementation tasks ({doneChildren}/{children.length} done)
              </span>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5 }}>
                {children.map((child) => {
                  const isDone =
                    child.state === 'closed' || child.status_label === 'status:done'
                  const tone = isDone
                    ? 'emerald'
                    : child.status_label === 'status:in-progress'
                      ? 'cobalt'
                      : child.status_label === 'status:changes-requested'
                        ? 'amber'
                        : child.status_label === 'status:ready-for-merge' ||
                            child.status_label === 'status:ready-for-uat'
                          ? 'teal'
                          : child.status_label === 'status:blocked'
                            ? 'ochre'
                            : child.status_label === 'status:needs-human'
                              ? 'crimson'
                              : 'slate'
                  const statusText = isDone
                    ? 'Done'
                    : child.status_label
                      ? formatStatusLabel(child.status_label)
                      : 'Queued'
                  return onSelectIssue ? (
                    <button
                      key={child.number}
                      type="button"
                      className={`btn btn-sm lifecycle-task-pill tone-${tone}`}
                      onClick={() => onSelectIssue(child.number)}
                      title={`#${child.number}: ${child.title} (${statusText})`}
                    >
                      {isDone ? (
                        <span className="lifecycle-task-check">✓</span>
                      ) : (
                        <span className={`lifecycle-task-dot tone-${tone}`} />
                      )}
                      <span className="mono">#{child.number}</span>
                      <span>
                        {child.title.slice(0, 28)}
                        {child.title.length > 28 ? '…' : ''}
                      </span>
                    </button>
                  ) : (
                    <span key={child.number} className={`badge badge-${tone} mono`}>
                      {isDone ? '✓ ' : ''}#{child.number}
                    </span>
                  )
                })}
              </div>
            </div>
          )}
        </div>

        {expandedOpen && (
          <IssueLifecycleModal
            issueNumber={issueNumber}
            highlightedRunId={highlightedRunId}
            refreshKey={refreshKey}
            onClose={() => setExpandedOpen(false)}
            onInspectRun={onInspectRun}
            onSelectIssue={onSelectIssue}
          />
        )}
      </>
    )
  }

  return (
    <>
      <LifecycleDiagramBody
        lifecycle={lifecycle}
        compact={compact}
        highlightedRunId={highlightedRunId}
        inspected={inspected}
        onHoverNode={setInspected}
        onInspectRun={onInspectRun}
        onSelectIssue={onSelectIssue}
        onExpand={() => setExpandedOpen(true)}
      />

      {expandedOpen && (
        <IssueLifecycleModal
          issueNumber={issueNumber}
          highlightedRunId={highlightedRunId}
          refreshKey={refreshKey}
          onClose={() => setExpandedOpen(false)}
          onInspectRun={onInspectRun}
          onSelectIssue={onSelectIssue}
        />
      )}
    </>
  )
}
