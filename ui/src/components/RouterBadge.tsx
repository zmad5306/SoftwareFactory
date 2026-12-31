import { ChevronDown, ChevronUp, GitFork, ShieldAlert, Sparkles, Zap } from 'lucide-react'
import { useState } from 'react'
import type {
  PlanRouteDecision,
  PreBuildRouteDecision,
  PreMergeRouteDecision,
  RunRouterDecisions,
} from '../types'

interface BadgePresentation {
  label: string
  tone: 'emerald' | 'teal' | 'cobalt' | 'amber' | 'ochre' | 'crimson' | 'slate'
  icon: 'local' | 'frontier' | 'adversarial' | 'split'
  tooltip: string
}

function formatRouteName(route: string): string {
  const map: Record<string, string> = {
    frontier_merge: 'Frontier merge',
    local_auto_merge: 'Local auto-merge',
    frontier_plan: 'Frontier plan',
    local_plan: 'Local plan',
    local_build: 'Local build',
    multi_step_local_build: 'Multi-step local build',
    frontier_build_escape: 'Frontier build',
    auto_split: 'Auto-split',
    needs_human: 'Needs human review',
  }
  return map[route] || route.replace(/_/g, ' ')
}

function formatRiskLabel(risk: string): string {
  if (!risk) return ''
  return `${risk.charAt(0).toUpperCase()}${risk.slice(1)} risk`
}

function buildTooltip(
  plan: PlanRouteDecision | null,
  preBuild: PreBuildRouteDecision | null,
  preMerge: PreMergeRouteDecision | null,
): string {
  const parts: string[] = []
  if (preMerge) {
    const modelStr = preMerge.resolved_model
      ? ` · ${preMerge.resolved_model}${preMerge.resolved_effort ? ` (${preMerge.resolved_effort})` : ''}`
      : ''
    parts.push(
      `Merge: ${formatRouteName(preMerge.route)} (${formatRiskLabel(preMerge.risk_level)}, score ${preMerge.complexity_score}/100${modelStr})`,
    )
    for (const r of preMerge.reasons.slice(0, 4)) {
      parts.push(`• ${r}`)
    }
  }
  if (preBuild) {
    const modelStr = preBuild.resolved_model
      ? ` · ${preBuild.resolved_model}${preBuild.resolved_effort ? ` (${preBuild.resolved_effort})` : ''}`
      : ''
    parts.push(
      `Build: ${formatRouteName(preBuild.route)} (${formatRiskLabel(preBuild.risk_level)}, score ${preBuild.complexity_score}/100${modelStr})`,
    )
    for (const r of preBuild.reasons.slice(0, 3)) {
      parts.push(`• ${r}`)
    }
  }
  if (plan) {
    const modelStr = plan.resolved_model
      ? ` · ${plan.resolved_model}${plan.resolved_effort ? ` (${plan.resolved_effort})` : ''}`
      : ''
    parts.push(`Plan: ${formatRouteName(plan.route)} (${formatRiskLabel(plan.risk_level)}${modelStr})`)
    for (const r of plan.reasons.slice(0, 3)) {
      parts.push(`• ${r}`)
    }
  }
  return parts.join('\n')
}

export function resolveRouterBadge(
  decisions: RunRouterDecisions | null | undefined,
): BadgePresentation | null {
  if (!decisions) return null
  const plan = decisions.plan ?? null
  const preBuild = decisions.pre_build ?? null
  const preMerge = decisions.pre_merge ?? null
  if (!plan && !preBuild && !preMerge) return null

  const tooltip = buildTooltip(plan, preBuild, preMerge)
  const frontierPlanUsed = plan?.route === 'frontier_plan'

  if (preMerge) {
    if (preMerge.route === 'local_auto_merge') {
      return {
        label: frontierPlanUsed ? 'Frontier Plan → Local Merge' : 'Local Auto-Merge',
        tone: frontierPlanUsed ? 'teal' : 'emerald',
        icon: frontierPlanUsed ? 'frontier' : 'local',
        tooltip,
      }
    }
    if (preMerge.consolidated_adversarial_security) {
      return {
        label: 'Frontier Merge + Security Review',
        tone: 'ochre',
        icon: 'adversarial',
        tooltip,
      }
    }
    const tierTone =
      preMerge.frontier_tier === 'deep'
        ? 'ochre'
        : preMerge.frontier_tier === 'standard'
          ? 'cobalt'
          : 'teal'
    return {
      label: `Frontier Merge (${preMerge.frontier_tier})`,
      tone: tierTone,
      icon: 'frontier',
      tooltip,
    }
  }

  if (preBuild) {
    if (preBuild.route === 'auto_split') {
      return {
        label: 'Auto-Split for Local',
        tone: 'amber',
        icon: 'split',
        tooltip,
      }
    }
    if (preBuild.route === 'frontier_build_escape') {
      return {
        label: `Frontier Build (${preBuild.frontier_tier})`,
        tone: 'amber',
        icon: 'frontier',
        tooltip,
      }
    }
    if (preBuild.route === 'needs_human') {
      return {
        label: 'Needs Human Review',
        tone: 'crimson',
        icon: 'adversarial',
        tooltip,
      }
    }
    if (preBuild.route === 'multi_step_local_build') {
      const stepsCount = preBuild.build_steps_count ?? 0
      const stepsSuffix = stepsCount > 0 ? ` (${stepsCount} steps)` : ''
      return {
        label: `Multi-Step Local Build${stepsSuffix}`,
        tone: frontierPlanUsed ? 'teal' : 'emerald',
        icon: frontierPlanUsed ? 'frontier' : 'local',
        tooltip,
      }
    }
    if (frontierPlanUsed) {
      return {
        label: 'Frontier Plan → Local Build',
        tone: 'teal',
        icon: 'frontier',
        tooltip,
      }
    }
    return {
      label: 'Local Build',
      tone: 'emerald',
      icon: 'local',
      tooltip,
    }
  }

  if (plan) {
    if (frontierPlanUsed) {
      return {
        label: `Frontier Plan (${plan.frontier_tier})`,
        tone: plan.frontier_tier === 'standard' ? 'cobalt' : 'teal',
        icon: 'frontier',
        tooltip,
      }
    }
    return {
      label: 'Local Plan',
      tone: 'emerald',
      icon: 'local',
      tooltip,
    }
  }

  return null
}

function BadgeIcon({ kind }: { kind: BadgePresentation['icon'] }) {
  if (kind === 'adversarial') return <ShieldAlert size={11} />
  if (kind === 'split') return <GitFork size={11} />
  if (kind === 'frontier') return <Sparkles size={11} />
  return <Zap size={11} />
}

interface RouterBadgeProps {
  decisions: RunRouterDecisions | null | undefined
  expandable?: boolean
  id?: string
}

export function RouterBadge({ decisions, expandable = true, id }: RouterBadgeProps) {
  const [expanded, setExpanded] = useState(false)
  const pres = resolveRouterBadge(decisions)
  if (!pres || !decisions) return null

  const plan = decisions.plan ?? null
  const preBuild = decisions.pre_build ?? null
  const preMerge = decisions.pre_merge ?? null
  const hasReasons =
    (plan?.reasons?.length ?? 0) > 0 ||
    (preBuild?.reasons?.length ?? 0) > 0 ||
    (preMerge?.reasons?.length ?? 0) > 0

  if (!expandable || !hasReasons) {
    return (
      <span
        id={id}
        className={`badge badge-${pres.tone} router-badge`}
        title={pres.tooltip}
      >
        <BadgeIcon kind={pres.icon} />
        <span>{pres.label}</span>
      </span>
    )
  }

  return (
    <span className="router-badge-wrap">
      <button
        id={id}
        type="button"
        className={`badge badge-${pres.tone} router-badge router-badge-btn`}
        title={pres.tooltip}
        aria-expanded={expanded}
        onClick={(e) => {
          e.stopPropagation()
          setExpanded((v) => !v)
        }}
      >
        <BadgeIcon kind={pres.icon} />
        <span>{pres.label}</span>
        {expanded ? <ChevronUp size={10} /> : <ChevronDown size={10} />}
      </button>

      {expanded && (
        <div
          className="router-reasons-popover"
          role="region"
          aria-label="Router decision audit trail"
          onClick={(e) => e.stopPropagation()}
        >
          {preMerge && (
            <div className="router-reasons-section">
              <div className="router-reasons-head mono">
                <strong>Merge</strong>
                <span>
                  {formatRouteName(preMerge.route)} · {formatRiskLabel(preMerge.risk_level)} · score{' '}
                  {preMerge.complexity_score}/100
                  {preMerge.resolved_model
                    ? ` · ${preMerge.resolved_model} (${preMerge.resolved_effort})`
                    : ' · local'}
                </span>
              </div>
              {preMerge.reasons.length > 0 && (
                <ul className="router-reasons-list">
                  {preMerge.reasons.map((r, i) => (
                    <li key={i}>{r}</li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {preBuild && (
            <div className="router-reasons-section">
              <div className="router-reasons-head mono">
                <strong>Build</strong>
                <span>
                  {formatRouteName(preBuild.route)} · {formatRiskLabel(preBuild.risk_level)} · score{' '}
                  {preBuild.complexity_score}/100
                  {preBuild.build_steps_count ? ` · ${preBuild.build_steps_count} steps` : ''}
                  {preBuild.resolved_model
                    ? ` · ${preBuild.resolved_model} (${preBuild.resolved_effort})`
                    : ' · local'}
                </span>
              </div>
              {preBuild.reasons.length > 0 && (
                <ul className="router-reasons-list">
                  {preBuild.reasons.map((r, i) => (
                    <li key={i}>{r}</li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {plan && (
            <div className="router-reasons-section">
              <div className="router-reasons-head mono">
                <strong>Plan</strong>
                <span>
                  {formatRouteName(plan.route)} · {formatRiskLabel(plan.risk_level)}
                  {plan.resolved_model
                    ? ` · ${plan.resolved_model} (${plan.resolved_effort})`
                    : ' · local'}
                </span>
              </div>
              {plan.reasons.length > 0 && (
                <ul className="router-reasons-list">
                  {plan.reasons.map((r, i) => (
                    <li key={i}>{r}</li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      )}
    </span>
  )
}
