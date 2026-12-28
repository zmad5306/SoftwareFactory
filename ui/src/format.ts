import type { ActiveRunState, IssueBucket, RunSummary, TokenUsage } from './types'

export const BUCKET_META: Record<
  IssueBucket,
  { label: string; shortLabel: string; description: string; tone: string }
> = {
  changes_requested: {
    label: 'Changes Requested',
    shortLabel: 'Rework',
    description: 'Preempts new work; re-enters Architect on existing PR branch',
    tone: 'amber',
  },
  ready_eligible: {
    label: 'Ready (Eligible)',
    shortLabel: 'Ready',
    description: 'All dependencies closed; eligible for immediate pickup',
    tone: 'emerald',
  },
  waiting_on_dependencies: {
    label: 'Waiting on Deps',
    shortLabel: 'Waiting',
    description: 'Marked ready, waiting for upstream issues to merge & close',
    tone: 'slate',
  },
  in_progress: {
    label: 'In Progress',
    shortLabel: 'Running',
    description: 'Actively executing in the 6-role LangGraph pipeline',
    tone: 'cobalt',
  },
  ready_for_uat: {
    label: 'Ready for UAT',
    shortLabel: 'UAT',
    description: 'PR open & internal gates passed; awaiting out-of-band merge',
    tone: 'teal',
  },
  blocked: {
    label: 'Blocked',
    shortLabel: 'Blocked',
    description: 'Missing prerequisite detected by PO or Architect',
    tone: 'ochre',
  },
  needs_human: {
    label: 'Needs Human',
    shortLabel: 'Needs Human',
    description: 'Rework or budget cap exceeded; requires human triage',
    tone: 'crimson',
  },
  done: {
    label: 'Done',
    shortLabel: 'Done',
    description: 'Closed / merged upstream',
    tone: 'sage',
  },
  untracked: {
    label: 'Untracked',
    shortLabel: 'Untracked',
    description: 'Open issue without a factory status:* label',
    tone: 'slate',
  },
}

export const PIPELINE_STAGES = [
  { key: 'product_owner', label: 'Product Owner', short: 'PO', role: 'product_owner' },
  { key: 'architect', label: 'Architect', short: 'Architect', role: 'architect' },
  { key: 'developer', label: 'Developer', short: 'Developer', role: 'developer' },
  { key: 'qa_gate', label: 'Pre-Review QA', short: 'QA Gate', role: 'qa_tester' },
  { key: 'specialist_reviewers', label: 'Specialists', short: 'Reviewers', role: 'code_reviewer' },
  { key: 'internal_uat', label: 'Internal UAT', short: 'Int. UAT', role: 'internal_uat' },
  { key: 'publish_pr', label: 'Publish PR', short: 'PR', role: 'publish_pr' },
  { key: 'external_uat', label: 'External UAT', short: 'Ext. UAT', role: 'external_uat' },
] as const

export function normalizeStageKey(stage: string): string {
  if (stage === 'qa_tester' || stage === 'qa_gate') return 'qa_gate'
  if (
    stage === 'code_reviewer' ||
    stage === 'security_reviewer' ||
    stage === 'ux_ui_reviewer' ||
    stage === 'specialist_reviewers'
  ) {
    return 'specialist_reviewers'
  }
  if (stage === 'ready_for_uat' || stage === 'publish_pr') return 'publish_pr'
  if (stage === 'external_uat') return 'external_uat'
  return stage
}

export type StageVisualStatus = 'active' | 'done' | 'failed' | 'stale' | 'skipped' | 'pending'

export interface ResolvedStageState {
  status: StageVisualStatus
  lastDecision: string | null
}

const REJECTING_DECISIONS = new Set(['fail', 'reject', 'blocked', 'error', 'request_changes'])

export function resolvePipelineStageStates(
  activeRun: ActiveRunState | null | undefined,
  lastRun?: RunSummary | null,
): Record<string, ResolvedStageState> {
  const result: Record<string, ResolvedStageState> = {}

  if (!activeRun) {
    const completedAll =
      lastRun?.final_status === 'status:ready-for-uat' || lastRun?.final_status === 'status:done'
    for (const stage of PIPELINE_STAGES) {
      const done =
        stage.key === 'external_uat'
          ? lastRun?.final_status === 'status:done'
          : completedAll
      result[stage.key] = {
        status: done ? 'done' : 'pending',
        lastDecision: null,
      }
    }
    return result
  }

  const currentStageKey = normalizeStageKey(activeRun.current_stage)
  const currentIdx = PIPELINE_STAGES.findIndex((s) => s.key === currentStageKey)

  // Group stage completions by normalized stage key and track decisions from the
  // most recent rework cycle that reached each stage. If multiple specialists run
  // in the same cycle, any rejecting decision takes precedence over an approve;
  // for sequential stages (e.g. developer fresh-context retries sharing a rework
  // cycle), always use the latest decision.
  const latestCycleByStage = new Map<string, number>()
  const decisionByStage = new Map<string, string>()

  for (const s of activeRun.stages) {
    const key = normalizeStageKey(s.stage || s.role)
    const cycle = s.rework_cycles ?? 0
    const decision = (s.decision || '').toLowerCase()
    const prevCycle = latestCycleByStage.get(key)

    if (prevCycle === undefined || cycle > prevCycle) {
      latestCycleByStage.set(key, cycle)
      decisionByStage.set(key, decision)
    } else if (cycle === prevCycle) {
      if (key === 'specialist_reviewers') {
        const prevDecision = decisionByStage.get(key) || ''
        if (REJECTING_DECISIONS.has(decision) || !REJECTING_DECISIONS.has(prevDecision)) {
          decisionByStage.set(key, decision)
        }
      } else {
        decisionByStage.set(key, decision)
      }
    }
  }

  for (let idx = 0; idx < PIPELINE_STAGES.length; idx++) {
    const stage = PIPELINE_STAGES[idx]
    const lastDecision = decisionByStage.get(stage.key) ?? null

    if (currentStageKey === stage.key) {
      result[stage.key] = { status: 'active', lastDecision }
      continue
    }

    if (stage.key === 'product_owner' && activeRun.is_rework && !lastDecision) {
      result[stage.key] = { status: 'skipped', lastDecision: null }
      continue
    }

    if (lastDecision && REJECTING_DECISIONS.has(lastDecision)) {
      result[stage.key] = { status: 'failed', lastDecision }
      continue
    }

    if (lastDecision) {
      // If execution looped back to an earlier stage (e.g. Developer reworking
      // after a downstream rejection), downstream stages that passed in a prior
      // cycle are stale until re-verified — never show a green checkmark.
      if (currentIdx >= 0 && idx > currentIdx) {
        result[stage.key] = { status: 'stale', lastDecision }
      } else {
        result[stage.key] = { status: 'done', lastDecision }
      }
      continue
    }

    result[stage.key] = { status: 'pending', lastDecision: null }
  }

  return result
}

export function formatRoleName(role: string): string {
  const map: Record<string, string> = {
    product_owner: 'Product Owner',
    architect: 'Architect',
    developer: 'Developer',
    developer_verification: 'Developer Local Checks',
    qa_tester: 'QA Gate / Tester',
    qa_gate: 'QA Gate',
    code_reviewer: 'Code Reviewer',
    security_reviewer: 'Security Reviewer',
    ux_ui_reviewer: 'UX/UI Reviewer',
    specialist_reviewers: 'Specialist Reviewers',
    internal_uat: 'Internal UAT',
    external_uat: 'External UAT',
    publish_pr: 'Publish PR',
    rework_router: 'Rework Router',
    ready_for_uat: 'Ready for UAT',
    blocked: 'Blocked',
    needs_human: 'Needs Human',
  }
  return map[role] || role.replace(/_/g, ' ')
}

export function formatStatusLabel(status: string | null): string {
  if (!status) return 'Untracked'
  const clean = status.replace(/^status:/, '')
  const map: Record<string, string> = {
    ready: 'Ready',
    'in-progress': 'In Progress',
    'ready-for-uat': 'Ready for UAT',
    'changes-requested': 'Changes Requested',
    blocked: 'Blocked',
    'needs-human': 'Needs Human',
    done: 'Done',
  }
  return map[clean] || clean
}

export function statusTone(status: string): string {
  const s = status.toLowerCase()
  if (s.includes('done')) return 'sage'
  if (s.includes('ready-for-uat') || s === 'accept' || s === 'approve' || s === 'pass') return 'teal'
  if (s.includes('ready') || s === 'proceed' || s === 'completed') return 'emerald'
  if (s.includes('changes-requested') || s === 'request_changes') return 'amber'
  if (s.includes('in-progress')) return 'cobalt'
  if (s.includes('blocked')) return 'ochre'
  if (s.includes('needs-human') || s === 'fail' || s === 'reject' || s === 'error') return 'crimson'
  return 'slate'
}

export function uncachedTokens(usage?: Partial<TokenUsage> | null): number {
  if (!usage) return 0
  const prompt = usage.prompt_tokens ?? 0
  const cached = usage.cached_tokens ?? 0
  const completion = usage.completion_tokens ?? 0
  return Math.max(0, prompt - cached) + completion
}

export function totalTokens(usage?: Partial<TokenUsage> | null): number {
  if (!usage) return 0
  return (usage.prompt_tokens ?? 0) + (usage.completion_tokens ?? 0)
}

export function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}k`
  return n.toLocaleString()
}

export function formatUsd(n: number): string {
  if (n === 0) return '$0.00'
  if (n < 0.01) return `$${n.toFixed(4)}`
  return `$${n.toFixed(3)}`
}

export function formatDuration(startedAt?: string, finishedAt?: string): string {
  if (!startedAt) return '—'
  const start = Date.parse(startedAt)
  const end = finishedAt ? Date.parse(finishedAt) : Date.now()
  if (Number.isNaN(start) || Number.isNaN(end) || end < start) return '—'
  const secs = Math.floor((end - start) / 1000)
  if (secs < 60) return `${secs}s`
  const mins = Math.floor(secs / 60)
  const rem = secs % 60
  return `${mins}m ${rem}s`
}

export function formatTimeShort(iso?: string): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

export function formatRelativeTime(iso?: string): string {
  if (!iso) return '—'
  const ts = Date.parse(iso)
  if (Number.isNaN(ts)) return '—'
  const diff = Math.max(0, Math.floor((Date.now() - ts) / 1000))
  if (diff < 60) return `${diff}s ago`
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`
  return `${Math.floor(diff / 86400)}d ago`
}
