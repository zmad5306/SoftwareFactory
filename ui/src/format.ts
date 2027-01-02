import type { ActiveRunState, IssueBucket, RunSummary, TokenUsage } from './types'

export const BUCKET_META: Record<
  IssueBucket,
  { label: string; shortLabel: string; description: string; tone: string }
> = {
  changes_requested: {
    label: 'Changes requested',
    shortLabel: 'Rework',
    description: 'Runs before ready issues; restarts at Plan on the existing PR branch',
    tone: 'amber',
  },
  ready_eligible: {
    label: 'Ready',
    shortLabel: 'Ready',
    description: 'All dependencies closed; ready to run',
    tone: 'emerald',
  },
  waiting_on_dependencies: {
    label: 'Waiting on dependencies',
    shortLabel: 'Waiting',
    description: 'Waiting for blocking issues to close',
    tone: 'slate',
  },
  in_progress: {
    label: 'In progress',
    shortLabel: 'Running',
    description: 'Currently running',
    tone: 'cobalt',
  },
  ready_for_merge: {
    label: 'Ready to merge',
    shortLabel: 'Merge',
    description: 'PR open and checks passed; waiting for merge gate',
    tone: 'teal',
  },
  blocked: {
    label: 'Blocked',
    shortLabel: 'Blocked',
    description: 'Missing prerequisite found during Spec or Plan',
    tone: 'ochre',
  },
  needs_human: {
    label: 'Needs human',
    shortLabel: 'Needs human',
    description: 'Stopped after hitting a retry or budget limit; needs review',
    tone: 'crimson',
  },
  done: {
    label: 'Done',
    shortLabel: 'Done',
    description: 'Merged or closed',
    tone: 'sage',
  },
  untracked: {
    label: 'Untracked',
    shortLabel: 'Untracked',
    description: 'Open issue without a factory status label',
    tone: 'slate',
  },
}

export const PIPELINE_STAGES = [
  { key: 'spec', label: 'Spec — requirements and scope', short: 'Spec', role: 'spec' },
  { key: 'plan', label: 'Plan — design and test plan', short: 'Plan', role: 'plan' },
  { key: 'build', label: 'Build — code changes and local checks', short: 'Build', role: 'build' },
  { key: 'test', label: 'Test — automated test suite', short: 'Test', role: 'test' },
  { key: 'review', label: 'Review — code, security, and UI', short: 'Review', role: 'code_review' },
  { key: 'accept', label: 'Accept — acceptance criteria check', short: 'Accept', role: 'accept' },
  { key: 'publish', label: 'Publish — open or update pull request', short: 'Publish', role: 'publish' },
  { key: 'merge', label: 'Merge — final review and merge', short: 'Merge', role: 'merge' },
] as const

export function normalizeStageKey(stage: string): string {
  if (stage === 'spec' || stage === 'product_owner') return 'spec'
  if (stage === 'plan' || stage === 'architect') return 'plan'
  if (
    stage === 'build' ||
    stage === 'developer' ||
    stage === 'fallback_unblock' ||
    stage === 'build_verification' ||
    stage === 'developer_verification'
  ) {
    return 'build'
  }
  if (stage === 'test' || stage === 'qa_tester' || stage === 'qa_gate') return 'test'
  if (
    stage === 'review' ||
    stage === 'code_review' ||
    stage === 'security_review' ||
    stage === 'adversarial_security' ||
    stage === 'adversarial_security_review' ||
    stage === 'ux_ui_review' ||
    stage === 'code_reviewer' ||
    stage === 'security_reviewer' ||
    stage === 'ux_ui_reviewer' ||
    stage === 'specialist_reviewers'
  ) {
    return 'review'
  }
  if (stage === 'accept' || stage === 'internal_uat') return 'accept'
  if (
    stage === 'publish' ||
    stage === 'publish_pr' ||
    stage === 'ready_for_merge' ||
    stage === 'ready_for_uat'
  ) {
    return 'publish'
  }
  if (stage === 'merge' || stage === 'external_uat' || stage === 'parent_accept') return 'merge'
  return stage
}

export type StageVisualStatus =
  | 'active'
  | 'done'
  | 'failed'
  | 'stale'
  | 'skipped'
  | 'prior'
  | 'pending'

export interface ResolvedStageState {
  status: StageVisualStatus
  lastDecision: string | null
  skippedReason?: string | null
}

const REJECTING_DECISIONS = new Set(['fail', 'reject', 'blocked', 'error', 'request_changes'])

export function resolvePipelineStageStates(
  activeRun: ActiveRunState | null | undefined,
  lastRun?: RunSummary | null,
  completed?: { summary?: RunSummary | null; error?: string | null } | null,
): Record<string, ResolvedStageState> {
  const result: Record<string, ResolvedStageState> = {}

  if (!activeRun) {
    const completedAll =
      lastRun?.final_status === 'status:ready-for-merge' ||
      lastRun?.final_status === 'status:ready-for-uat' ||
      lastRun?.final_status === 'status:done'
    const skippedMap = lastRun?.skipped_stages ?? {}
    for (const stage of PIPELINE_STAGES) {
      const explicitSkipReason = skippedMap[stage.key]
      if (explicitSkipReason) {
        result[stage.key] = {
          status: 'skipped',
          lastDecision: null,
          skippedReason: explicitSkipReason,
        }
        continue
      }
      if (stage.key === 'spec' && lastRun?.is_rework) {
        result[stage.key] = { status: 'skipped', lastDecision: null }
        continue
      }
      const done =
        stage.key === 'merge' ? lastRun?.final_status === 'status:done' : completedAll
      result[stage.key] = {
        status: done ? 'done' : 'pending',
        lastDecision: null,
      }
    }
    return result
  }

  const currentStageKey = normalizeStageKey(activeRun.current_stage)
  const currentIdx = PIPELINE_STAGES.findIndex((s) => s.key === currentStageKey)
  const skippedMap = activeRun.skipped_stages ?? {}
  const isStandaloneUat = Boolean(
    activeRun.is_standalone_uat || (activeRun.run_id || '').startsWith('uat-'),
  )

  // Group stage completions by normalized phase key and track decisions from the
  // most recent rework cycle that reached each phase. If multiple reviewers run
  // in the same cycle, any rejecting decision takes precedence over an approve;
  // for sequential phases (e.g. Build fresh-context retries sharing a rework
  // cycle), always use the latest decision. Also track chronological stage
  // indices so stages bypassed in a post-assist pass (even when rework_cycles
  // did not increment, such as Merge self-heal Frontier assist recovery) are
  // reliably identified as skipped.
  const latestCycleByStage = new Map<string, number>()
  const latestIndexByStage = new Map<string, number>()
  const decisionByStage = new Map<string, string>()
  let lastBuildPassIndex = -1

  for (let i = 0; i < activeRun.stages.length; i++) {
    const s = activeRun.stages[i]
    const key = normalizeStageKey(s.stage || s.role)
    const cycle = s.rework_cycles ?? 0
    const decision = (s.decision || '').toLowerCase()
    const prevCycle = latestCycleByStage.get(key)

    latestIndexByStage.set(key, i)
    if (key === 'build') {
      lastBuildPassIndex = i
    }

    if (prevCycle === undefined || cycle > prevCycle) {
      latestCycleByStage.set(key, cycle)
      decisionByStage.set(key, decision)
    } else if (cycle === prevCycle) {
      if (key === 'review') {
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
    const lastStageIdx = latestIndexByStage.get(stage.key) ?? -1

    if (currentStageKey === stage.key) {
      if (completed) {
        const finalStatus = completed.summary?.final_status
        if (completed.error) {
          result[stage.key] = { status: 'failed', lastDecision: lastDecision || 'error' }
        } else if (finalStatus === 'status:done') {
          result[stage.key] = {
            status: 'done',
            lastDecision: lastDecision || (stage.key === 'merge' ? 'merged' : 'done'),
          }
        } else if (
          finalStatus === 'status:ready-for-merge' ||
          finalStatus === 'status:ready-for-uat'
        ) {
          result[stage.key] = { status: 'done', lastDecision: lastDecision || 'ready' }
        } else if (finalStatus === 'status:changes-requested') {
          result[stage.key] = {
            status: 'failed',
            lastDecision: lastDecision || 'request_changes',
          }
        } else if (
          finalStatus === 'status:needs-human' ||
          finalStatus === 'status:blocked' ||
          finalStatus === 'status:failed'
        ) {
          result[stage.key] = { status: 'failed', lastDecision: lastDecision || 'blocked' }
        } else if (lastDecision && REJECTING_DECISIONS.has(lastDecision)) {
          result[stage.key] = { status: 'failed', lastDecision }
        } else {
          result[stage.key] = { status: 'done', lastDecision: lastDecision || 'done' }
        }
      } else {
        result[stage.key] = { status: 'active', lastDecision }
      }
      continue
    }

    const explicitSkipReason = skippedMap[stage.key]
    if (explicitSkipReason) {
      result[stage.key] = {
        status: 'skipped',
        lastDecision: null,
        skippedReason: explicitSkipReason,
      }
      continue
    }

    if (stage.key === 'spec' && activeRun.is_rework && !lastDecision) {
      result[stage.key] = { status: 'skipped', lastDecision: null }
      continue
    }

    // When execution has moved past Review/Accept (to Publish or Merge) after a
    // Build or Frontier Assist pass without executing Review/Accept in that pass
    // (e.g. Frontier Build Track or Fast Rework Track), mark them skipped.
    if (
      (stage.key === 'review' || stage.key === 'accept') &&
      currentIdx > idx &&
      lastBuildPassIndex >= 0 &&
      lastStageIdx < lastBuildPassIndex
    ) {
      result[stage.key] = { status: 'skipped', lastDecision: null }
      continue
    }

    if (lastDecision && REJECTING_DECISIONS.has(lastDecision)) {
      result[stage.key] = { status: 'failed', lastDecision }
      continue
    }

    if (lastDecision) {
      // If execution looped back to an earlier phase (e.g. Build reworking
      // after a downstream rejection), downstream phases that passed in a prior
      // cycle are stale until re-verified — never show a green checkmark.
      if (currentIdx >= 0 && idx > currentIdx) {
        result[stage.key] = { status: 'stale', lastDecision }
      } else {
        result[stage.key] = { status: 'done', lastDecision }
      }
      continue
    }

    if (stage.key === 'publish' && !lastDecision && currentIdx > idx) {
      result[stage.key] = { status: 'done', lastDecision: 'published' }
      continue
    }

    if (currentIdx > idx) {
      result[stage.key] = {
        status: 'prior',
        lastDecision: 'prior_run',
        skippedReason: isStandaloneUat
          ? 'Completed in an earlier run — this standalone Merge gate run reviews the existing PR directly.'
          : 'Completed before this stage began.',
      }
      continue
    }

    result[stage.key] = { status: 'pending', lastDecision: null }
  }

  return result
}

export function formatRoleName(role: string): string {
  const map: Record<string, string> = {
    spec: 'Spec',
    plan: 'Plan',
    build: 'Build',
    fallback_unblock: 'Frontier assist',
    build_verification: 'Local checks',
    test: 'Test',
    code_review: 'Code review',
    security_review: 'Security review',
    adversarial_security: 'Security audit',
    adversarial_security_review: 'Security audit',
    ux_ui_review: 'UX/UI review',
    review: 'Review',
    accept: 'Accept',
    publish: 'Publish',
    merge: 'Merge',
    parent_accept: 'Parent story check',
    self_heal: 'Self-heal',
    rescoper: 'Task breakdown',
    rescope: 'Task breakdown',
    block_resolver: 'Block resolver',
    resolve_block: 'Block resolver',
    refinement: 'Intake',
    rework_router: 'Retry routing',
    ready_for_merge: 'Ready to merge',
    blocked: 'Blocked',
    needs_human: 'Needs human',
    // Legacy aliases for historical SQLite runs
    product_owner: 'Spec',
    architect: 'Plan',
    developer: 'Build',
    developer_verification: 'Local checks',
    qa_tester: 'Test',
    qa_gate: 'Test',
    code_reviewer: 'Code review',
    security_reviewer: 'Security review',
    ux_ui_reviewer: 'UX/UI review',
    specialist_reviewers: 'Review',
    internal_uat: 'Accept',
    external_uat: 'Merge',
    publish_pr: 'Publish',
    ready_for_uat: 'Ready to merge',
  }
  return map[role] || role.replace(/_/g, ' ')
}

export function formatFrontierPurposeSummary(
  byPurpose?: Record<string, number> | null,
): string {
  if (!byPurpose) return ''
  const entries: [string, number][] = [
    ['plan', byPurpose.plan ?? 0],
    ['assist', byPurpose.fallback_unblock ?? 0],
    ['resolve', byPurpose.block_resolver ?? 0],
    ['security', byPurpose.adversarial_security ?? 0],
    ['merge', byPurpose.merge ?? 0],
    ['breakdown', byPurpose.rescope ?? 0],
  ]
  const nonZero = entries.filter(([, count]) => count > 0).map(([k, count]) => `${k} ${count}`)
  return nonZero.join(' · ')
}

export function formatProvenanceBadge(badge?: string | null): {
  label: string
  tone: string
  description: string
} {
  switch (badge) {
    case 'frontier_unblocked':
      return {
        label: 'Frontier assist',
        tone: 'amber',
        description: 'A frontier model stepped in to unblock a stalled local build',
      }
    case 'frontier_security_audited':
      return {
        label: 'Security audited',
        tone: 'cobalt',
        description: 'High-risk diff received a read-only frontier security review',
      }
    case 'frontier_merged':
      return {
        label: 'Frontier merged',
        tone: 'cobalt',
        description: 'Built locally and verified at the merge gate by a frontier model',
      }
    case 'frontier_planned':
      return {
        label: 'Frontier plan',
        tone: 'teal',
        description: 'Planned read-only by a frontier model and built by local AI',
      }
    case 'frontier_rescoped':
      return {
        label: 'Task breakdown',
        tone: 'teal',
        description: 'Broken down into tracked implementation tasks',
      }
    case 'local_only':
    default:
      return {
        label: 'Local only',
        tone: 'emerald',
        description: 'Completed using only local models',
      }
  }
}

export function formatTierLabel(tier?: string | null): string {
  if (tier === 'frontier') return 'Frontier'
  if (tier === 'deterministic') return 'Auto'
  return 'Local'
}

export function tierTone(tier?: string | null, role?: string | null): string {
  if (tier === 'deterministic') return 'slate'
  if (tier === 'frontier') {
    if (role === 'fallback_unblock') return 'amber'
    if (role === 'adversarial_security' || role === 'adversarial_security_review') return 'ochre'
    return 'cobalt'
  }
  return 'emerald'
}

export function isIssueBacklog(statusLabel: string | null | undefined, labels?: string[]): boolean {
  if (statusLabel?.toLowerCase() === 'status:backlog') return true
  return Boolean(labels?.some((l) => l.toLowerCase() === 'status:backlog'))
}

export function isIssueUnready(statusLabel: string | null | undefined, labels?: string[]): boolean {
  return isIssueBacklog(statusLabel, labels) || !statusLabel
}

export function formatStatusLabel(status: string | null): string {
  if (!status) return 'Untracked'
  const clean = status.replace(/^status:/, '')
  const map: Record<string, string> = {
    backlog: 'Backlog',
    ready: 'Ready',
    'in-progress': 'In progress',
    'ready-for-merge': 'Ready to merge',
    'ready-for-uat': 'Ready to merge',
    'changes-requested': 'Changes requested',
    blocked: 'Blocked',
    'needs-rescope': 'Needs breakdown',
    tracking: 'Tracking',
    'needs-human': 'Needs human',
    done: 'Done',
  }
  return map[clean] || clean
}

export function statusTone(status: string): string {
  const s = status.toLowerCase()
  if (s.includes('done')) return 'sage'
  if (
    s.includes('ready-for-merge') ||
    s.includes('ready-for-uat') ||
    s.includes('tracking') ||
    s === 'accept' ||
    s === 'approve' ||
    s === 'pass'
  ) {
    return 'teal'
  }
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

export function formatTokens(n?: number | null): string {
  const val = typeof n === 'number' && Number.isFinite(n) ? n : 0
  if (val >= 1_000_000) return `${(val / 1_000_000).toFixed(2)}M`
  if (val >= 10_000) return `${(val / 1_000).toFixed(1)}k`
  return val.toLocaleString()
}

export function formatTps(n?: number | null): string {
  if (n == null || !Number.isFinite(n) || n <= 0) return '0.0'
  return n.toFixed(1)
}

export function formatUsd(n?: number | null): string {
  const val = typeof n === 'number' && Number.isFinite(n) ? n : 0
  if (val === 0) return '$0.00'
  if (val < 0.01) return `$${val.toFixed(4)}`
  return `$${val.toFixed(3)}`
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

export function formatStageDecision(decision: string | null | undefined): string | null {
  if (!decision) return null
  const key = decision.toLowerCase().trim()
  const map: Record<string, string> = {
    proceed: 'done',
    approve: 'approved',
    pass: 'passed',
    passed: 'passed',
    reject: 'rejected',
    fail: 'failed',
    failed: 'failed',
    request_changes: 'changes',
    needs_rescope: 'split',
    blocked: 'blocked',
    error: 'error',
    published: 'PR open',
    prior_run: 'prior run',
    ready: 'ready',
    done: 'done',
    merged: 'merged',
  }
  return map[key] || decision.replace(/_/g, ' ')
}

export interface PlainRunBriefing {
  headline: string
  whyLines: string[]
  tone: 'cobalt' | 'amber' | 'teal' | 'emerald'
}

export interface PlainOutcomeBriefing {
  headline: string
  detail: string
  nextStep: string
  tone: 'emerald' | 'amber' | 'crimson' | 'teal' | 'slate'
}

export interface IterationSummary {
  badge: string
  sentence: string
  tone: 'cobalt' | 'amber' | 'teal' | 'emerald'
  hasReworkDetail: boolean
}

export interface IterationSummaryContext {
  splitFrom?: number | null
  isParentAcceptanceFollowup?: boolean
  priorRunCount?: number
}

function cleanReasonPrefix(raw: string): string {
  return (raw || '')
    .trim()
    .replace(/^External UAT requested changes\s*\([^)]*\):\s*/i, '')
    .replace(/^Merge gate requested changes\s*\([^)]*\):\s*/i, '')
    .replace(/^Requesting changes on PR #\d+\s*\(Issue #\d+\):\s*/i, '')
    .trim()
}

function capitalizeFirst(text: string): string {
  if (!text) return ''
  return `${text.charAt(0).toUpperCase()}${text.slice(1)}`
}

function lowerFirst(text: string): string {
  if (!text) return ''
  return `${text.charAt(0).toLowerCase()}${text.slice(1)}`
}

function isDevBuildRetryEvent(rw: {
  rejecting_gate: string
  is_dev_retry?: boolean
}): boolean {
  if (rw.is_dev_retry) return true
  const gate = (rw.rejecting_gate || '').trim().toLowerCase()
  return gate === 'build_verification' || gate === 'developer_verification'
}

function describeGateFailure(rw: {
  rejecting_gate: string
  summary?: string
  feedback?: string
  is_dev_retry?: boolean
}): {
  badge: string
  fixPhrase: string
  afterPhrase: string
  gateKind: 'build' | 'test' | 'review' | 'accept' | 'other'
} {
  const gate = (rw.rejecting_gate || '').trim().toLowerCase()
  const summary = (rw.summary || '').trim()
  const feedback = (rw.feedback || '').trim()
  const combined = `${summary} ${feedback}`.toLowerCase()

  if (gate === 'accept' || gate === 'internal_uat') {
    return {
      badge: 'Rework · Acceptance',
      fixPhrase: 'Addressing acceptance feedback',
      afterPhrase: 'after acceptance fixes',
      gateKind: 'accept',
    }
  }
  if (gate === 'test' || gate === 'qa_tester' || gate === 'qa_gate') {
    if (
      combined.includes('integrity') ||
      combined.includes('carve_out') ||
      combined.includes('conformance') ||
      combined.includes('stub')
    ) {
      return {
        badge: 'Rework · Integrity',
        fixPhrase: 'Fixing integrity check issues',
        afterPhrase: 'after fixing integrity issues',
        gateKind: 'test',
      }
    }
    if (
      combined.includes('ui verification') ||
      combined.includes('console error') ||
      combined.includes('page error')
    ) {
      return {
        badge: 'Rework · UI checks',
        fixPhrase: 'Fixing failed UI checks',
        afterPhrase: 'after fixing UI checks',
        gateKind: 'test',
      }
    }
    return {
      badge: 'Rework · Tests',
      fixPhrase: 'Fixing failed tests',
      afterPhrase: 'after fixing tests',
      gateKind: 'test',
    }
  }
  if (gate === 'build_verification' || gate === 'developer_verification') {
    if (combined.includes('zero file modifications')) {
      return {
        badge: 'Build retry',
        fixPhrase: 'Retrying build after no file changes',
        afterPhrase: 'after build retry',
        gateKind: 'build',
      }
    }
    if (
      combined.includes('lint') ||
      combined.includes('ruff') ||
      combined.includes('oxlint') ||
      combined.includes('eslint') ||
      combined.includes('clippy')
    ) {
      return {
        badge: 'Build retry · Lint',
        fixPhrase: 'Fixing failed lint checks',
        afterPhrase: 'after fixing lint checks',
        gateKind: 'build',
      }
    }
    if (
      combined.includes('typecheck') ||
      combined.includes('mypy') ||
      combined.includes('tsc') ||
      combined.includes('type error')
    ) {
      return {
        badge: 'Build retry · Types',
        fixPhrase: 'Fixing type errors',
        afterPhrase: 'after fixing type errors',
        gateKind: 'build',
      }
    }
    return {
      badge: 'Build retry · Tests',
      fixPhrase: 'Fixing failed build checks',
      afterPhrase: 'after fixing build checks',
      gateKind: 'build',
    }
  }
  if (
    gate === 'adversarial_security' ||
    combined.includes('adversarial security') ||
    combined.includes('frontier security')
  ) {
    return {
      badge: 'Rework · Security',
      fixPhrase: 'Addressing security audit feedback',
      afterPhrase: 'after security fixes',
      gateKind: 'review',
    }
  }
  if (
    gate === 'security_review' ||
    gate === 'security_reviewer' ||
    combined.includes('[security') ||
    combined.includes('security_review')
  ) {
    return {
      badge: 'Rework · Security',
      fixPhrase: 'Addressing security review feedback',
      afterPhrase: 'after security fixes',
      gateKind: 'review',
    }
  }
  if (
    gate === 'ux_ui_review' ||
    gate === 'ux_ui_reviewer' ||
    combined.includes('[ux') ||
    combined.includes('ux_ui')
  ) {
    return {
      badge: 'Rework · UX/UI',
      fixPhrase: 'Addressing UX/UI review feedback',
      afterPhrase: 'after UX/UI fixes',
      gateKind: 'review',
    }
  }
  if (
    gate === 'review' ||
    gate === 'code_review' ||
    gate === 'code_reviewer' ||
    gate.includes('review')
  ) {
    return {
      badge: 'Rework · Review',
      fixPhrase: 'Addressing code review feedback',
      afterPhrase: 'after review fixes',
      gateKind: 'review',
    }
  }
  return {
    badge: 'Rework',
    fixPhrase: 'Addressing gate feedback',
    afterPhrase: 'after rework',
    gateKind: 'other',
  }
}

function describeInitialStagePhrase(activeRun: ActiveRunState): string {
  const stage = (activeRun.current_stage || '').trim().toLowerCase()
  const isFrontier = activeRun.active_tier === 'frontier'
  const prNum = activeRun.pr_number ?? activeRun.existing_pr_number
  const prTag = prNum ? `PR #${prNum}` : 'pull request'

  if (stage === 'workspace_prep' || stage === 'init') {
    return 'setting up workspace'
  }
  if (stage === 'spec' || stage === 'product_owner') {
    return 'checking requirements'
  }
  if (stage === 'plan' || stage === 'architect') {
    return isFrontier ? 'planning with Frontier' : 'creating implementation plan'
  }
  if (stage === 'build' || stage === 'developer') {
    const activeStep = activeRun.active_build_step
    if (activeStep && activeStep.total_steps >= 2) {
      return `building step ${activeStep.step_index}/${activeStep.total_steps}`
    }
    return 'implementing changes locally'
  }
  if (stage === 'test' || stage === 'qa_tester' || stage === 'qa_gate') {
    return 'running tests and lint checks'
  }
  if (stage === 'adversarial_security' || stage === 'adversarial_security_review') {
    return 'running Frontier security audit'
  }
  if (stage === 'security_review' || stage === 'security_reviewer') {
    return 'running security review'
  }
  if (stage === 'ux_ui_review' || stage === 'ux_ui_reviewer') {
    return 'running UX/UI review'
  }
  if (stage === 'review' || stage === 'code_review' || stage === 'code_reviewer') {
    return 'reviewing changes'
  }
  if (stage === 'accept' || stage === 'internal_uat') {
    return 'checking acceptance criteria'
  }
  if (stage === 'publish' || stage === 'publish_pr') {
    return `publishing ${prTag}`
  }
  if (stage === 'merge' || stage === 'external_uat') {
    if (activeRun.router_decisions?.pre_merge?.route === 'local_auto_merge') {
      return prNum ? `auto-merging PR #${prNum} locally` : 'auto-merging locally'
    }
    return prNum ? `running Merge gate checks on PR #${prNum}` : 'running Merge gate checks'
  }
  return ''
}

export function buildIterationSummary(
  activeRun: ActiveRunState,
  ctx: IterationSummaryContext = {},
): IterationSummary {
  const splitFrom = activeRun.split_from ?? ctx.splitFrom ?? null
  const isFollowup = Boolean(
    activeRun.is_parent_acceptance_followup || ctx.isParentAcceptanceFollowup,
  )
  const isStandaloneUat = Boolean(
    activeRun.is_standalone_uat || (activeRun.run_id || '').startsWith('uat-'),
  )
  const priorRuns = Math.max(activeRun.prior_run_count ?? 0, ctx.priorRunCount ?? 0)
  const stage = (activeRun.current_stage || '').trim().toLowerCase()
  const prNum = activeRun.pr_number ?? activeRun.existing_pr_number ?? null
  const prRef = prNum ? `PR #${prNum}` : null
  const reworkEvents = activeRun.rework_events ?? []
  const latestRw = reworkEvents.length > 0 ? reworkEvents[reworkEvents.length - 1] : null
  const isInBuildStage =
    stage === 'build' || stage === 'developer' || stage === 'fallback_unblock'

  // A local build-verification retry is only active while still in Build/Fallback.
  // Once Build succeeds and moves on to Test/Review/Accept, fall back to any gate rework event.
  const effectiveRw =
    latestRw && (!isDevBuildRetryEvent(latestRw) || isInBuildStage)
      ? latestRw
      : [...reworkEvents].reverse().find((rw) => !isDevBuildRetryEvent(rw)) ?? null

  // 1. Parent story final Frontier checks
  if (stage === 'parent_accept') {
    const targetParent = activeRun.parent_accept_issue_number ?? splitFrom
    return {
      badge: 'Story checks',
      tone: 'teal',
      hasReworkDetail: false,
      sentence:
        targetParent != null
          ? `Running final story checks on #${targetParent}.`
          : 'Running final story checks.',
    }
  }

  // 2. Rescope / breakdown
  if (stage === 'rescope' || stage === 'rescoper') {
    return {
      badge: 'Splitting',
      tone: 'amber',
      hasReworkDetail: false,
      sentence: 'Splitting into smaller tasks.',
    }
  }

  // 3. Standalone Merge gate run
  if (isStandaloneUat) {
    return {
      badge: 'Merge gate',
      tone: 'teal',
      hasReworkDetail: false,
      sentence: prRef ? `Running Merge gate checks on ${prRef}.` : 'Running Merge gate checks.',
    }
  }

  // 4. Frontier assist active
  if (stage === 'fallback_unblock') {
    if (latestRw) {
      const { fixPhrase } = describeGateFailure(latestRw)
      return {
        badge: 'Frontier assist',
        tone: 'amber',
        hasReworkDetail: true,
        sentence: `Frontier assist ${lowerFirst(fixPhrase)}.`,
      }
    }
    return {
      badge: 'Frontier assist',
      tone: 'amber',
      hasReworkDetail: reworkEvents.length > 0,
      sentence: 'Frontier assist finishing the build.',
    }
  }

  // 5. In-run rework or active build retry
  if (effectiveRw) {
    const { badge, fixPhrase, afterPhrase, gateKind } = describeGateFailure(effectiveRw)
    if (stage === 'test' || stage === 'qa_tester' || stage === 'qa_gate') {
      return {
        badge,
        tone: 'amber',
        hasReworkDetail: true,
        sentence:
          gateKind === 'test' ? 'Re-running tests.' : `Re-running tests ${afterPhrase}.`,
      }
    }
    if (
      stage === 'review' ||
      stage === 'code_review' ||
      stage === 'security_review' ||
      stage === 'adversarial_security' ||
      stage === 'adversarial_security_review' ||
      stage === 'ux_ui_review' ||
      stage === 'code_reviewer' ||
      stage === 'security_reviewer' ||
      stage === 'ux_ui_reviewer'
    ) {
      return {
        badge,
        tone: 'amber',
        hasReworkDetail: true,
        sentence:
          gateKind === 'review'
            ? 'Re-reviewing changes.'
            : `Re-reviewing changes ${afterPhrase}.`,
      }
    }
    if (stage === 'accept' || stage === 'internal_uat') {
      return {
        badge,
        tone: 'amber',
        hasReworkDetail: true,
        sentence:
          gateKind === 'accept'
            ? 'Re-checking acceptance criteria.'
            : `Re-checking acceptance criteria ${afterPhrase}.`,
      }
    }
    if (stage === 'publish' || stage === 'publish_pr') {
      return {
        badge,
        tone: 'teal',
        hasReworkDetail: true,
        sentence: 'Publishing updated changes.',
      }
    }
    if (stage === 'merge' || stage === 'external_uat') {
      return {
        badge,
        tone: 'teal',
        hasReworkDetail: true,
        sentence: prRef
          ? `Running Merge gate on updated ${prRef}.`
          : 'Running Merge gate on updated changes.',
      }
    }
    return {
      badge,
      tone: 'amber',
      hasReworkDetail: true,
      sentence: `${fixPhrase}.`,
    }
  }

  // 6. Cross-run PR rework (`status:changes-requested`)
  if (activeRun.is_rework) {
    const src = (activeRun.rework_source || '').trim().toLowerCase()
    const hasDetail = Boolean(activeRun.rework_reason_summary || reworkEvents.length > 0)
    if (src === 'ci_failed') {
      return {
        badge: 'Rework · CI',
        tone: 'amber',
        hasReworkDetail: hasDetail,
        sentence: prRef ? `Fixing failed CI checks on ${prRef}.` : 'Fixing failed CI checks.',
      }
    }
    if (src === 'merge_gate') {
      return {
        badge: 'Rework · Merge gate',
        tone: 'amber',
        hasReworkDetail: hasDetail,
        sentence: prRef
          ? `Addressing Merge gate feedback on ${prRef}.`
          : 'Addressing Merge gate feedback.',
      }
    }
    if (src === 'human_review') {
      return {
        badge: 'Rework · Review',
        tone: 'amber',
        hasReworkDetail: hasDetail,
        sentence: prRef
          ? `Addressing review feedback on ${prRef}.`
          : 'Addressing PR review feedback.',
      }
    }
    return {
      badge: 'PR rework',
      tone: 'amber',
      hasReworkDetail: hasDetail,
      sentence: prRef
        ? `Addressing requested changes on ${prRef}.`
        : 'Addressing requested changes.',
    }
  }

  // 7. Initial pass or retry pass
  const stagePhrase = describeInitialStagePhrase(activeRun)
  if (priorRuns > 0) {
    return {
      badge: isFollowup ? 'Story follow-up' : 'Retry pass',
      tone: 'amber',
      hasReworkDetail: false,
      sentence: stagePhrase
        ? `Attempt #${priorRuns + 1} — ${stagePhrase}.`
        : `Retrying (attempt #${priorRuns + 1}).`,
    }
  }
  if (isFollowup) {
    const prefix = splitFrom != null ? `Follow-up from story #${splitFrom}` : 'Story follow-up'
    return {
      badge: 'Story follow-up',
      tone: 'teal',
      hasReworkDetail: false,
      sentence: stagePhrase ? `${prefix} — ${stagePhrase}.` : `${prefix}.`,
    }
  }
  return {
    badge: 'Initial pass',
    tone:
      stage === 'merge' && activeRun.router_decisions?.pre_merge?.route === 'local_auto_merge'
        ? 'emerald'
        : 'cobalt',
    hasReworkDetail: false,
    sentence: stagePhrase ? `${capitalizeFirst(stagePhrase)}.` : 'Running initial pass.',
  }
}

export function buildActiveRunBriefing(activeRun: ActiveRunState): PlainRunBriefing {
  const stage = (activeRun.current_stage || '').toLowerCase()
  const prTag = activeRun.pr_number
    ? `PR #${activeRun.pr_number}`
    : activeRun.existing_pr_number
      ? `PR #${activeRun.existing_pr_number}`
      : 'the pull request'
  const rd = activeRun.router_decisions
  const isFrontier = activeRun.active_tier === 'frontier'

  let headline = 'Working through the automated pipeline.'
  let tone: PlainRunBriefing['tone'] = 'cobalt'

  if (stage === 'workspace_prep' || stage === 'init') {
    headline = activeRun.is_rework
      ? `Checking out the existing branch for ${prTag} so the requested changes can be fixed.`
      : 'Setting up an isolated workspace and branch for this issue.'
  } else if (stage === 'spec' || stage === 'product_owner') {
    headline = 'Checking the issue requirements and scope before planning the work.'
  } else if (stage === 'plan' || stage === 'architect') {
    if (activeRun.is_rework) {
      headline = isFrontier
        ? 'Frontier is updating the plan to address the requested changes.'
        : 'Updating the plan to address the requested changes.'
    } else {
      headline = isFrontier
        ? 'Frontier is designing the implementation plan so the local model can build it cleanly.'
        : 'Creating the implementation plan locally.'
    }
  } else if (stage === 'fallback_unblock') {
    headline = 'Frontier assist stepped in to finish the build.'
    tone = 'amber'
  } else if (stage === 'build' || stage === 'developer') {
    const activeStep = activeRun.active_build_step
    if (activeStep && activeStep.total_steps >= 2) {
      headline = `Building step ${activeStep.step_index} of ${activeStep.total_steps} locally: ${activeStep.title}.`
    } else if (activeRun.is_rework) {
      headline = 'Applying the requested fixes locally and running local checks.'
    } else {
      headline = 'Writing the code changes locally and verifying them with local checks.'
    }
  } else if (stage === 'test' || stage === 'qa_tester' || stage === 'qa_gate') {
    headline = 'Running the automated test suite, lint, and integrity checks.'
    tone = 'teal'
  } else if (stage === 'adversarial_security' || stage === 'adversarial_security_review') {
    headline = 'Running a Frontier security audit on the changes.'
    tone = 'amber'
  } else if (
    stage === 'review' ||
    stage === 'code_review' ||
    stage === 'security_review' ||
    stage === 'ux_ui_review' ||
    stage === 'code_reviewer' ||
    stage === 'security_reviewer' ||
    stage === 'ux_ui_reviewer'
  ) {
    if (stage.includes('security')) {
      headline = 'Reviewing the code locally for security issues and edge cases.'
    } else if (stage.includes('ux_ui')) {
      headline = 'Reviewing the UI and user experience changes.'
    } else {
      headline = 'Reviewing the code changes locally for bugs before opening a pull request.'
    }
  } else if (stage === 'accept' || stage === 'internal_uat') {
    headline = 'Checking the finished changes against every acceptance criterion.'
    tone = 'teal'
  } else if (stage === 'publish' || stage === 'publish_pr') {
    headline = `Pushing the updated branch and syncing ${prTag} on GitHub.`
    tone = 'teal'
  } else if (stage === 'parent_accept') {
    headline =
      'Verifying the parent user story end-to-end across all completed tasks before closing it.'
    tone = 'teal'
  } else if (stage === 'merge' || stage === 'external_uat') {
    if (rd?.pre_merge?.consolidated_adversarial_security) {
      headline = `Running the final Merge gate check and Frontier security audit on ${prTag}.`
      tone = 'amber'
    } else if (rd?.pre_merge?.route === 'local_auto_merge') {
      headline = `All checks passed — auto-merging ${prTag} locally.`
      tone = 'emerald'
    } else {
      headline = `Running the final Merge gate review on ${prTag} before merging.`
      tone = 'teal'
    }
  } else if (stage === 'rescope' || stage === 'rescoper') {
    headline = 'Breaking this issue into smaller, well-scoped tasks.'
    tone = 'amber'
  }

  const whyLines: string[] = []
  const pushUnique = (line: string) => {
    const clean = line.trim()
    if (!clean) return
    if (!whyLines.some((existing) => existing.toLowerCase() === clean.toLowerCase())) {
      whyLines.push(clean)
    }
  }

  // Always keep explaining why Frontier assist stepped in (both during and after Build).
  if (activeRun.fallback_reason) {
    pushUnique(
      stage === 'fallback_unblock'
        ? activeRun.fallback_reason
        : `Frontier assist handled Build: ${activeRun.fallback_reason}`,
    )
  }

  // Surface the most relevant router decision reason directly so users don't have to hunt popovers.
  if (
    (stage === 'merge' || stage === 'external_uat') &&
    rd?.pre_merge?.reasons?.length
  ) {
    pushUnique(rd.pre_merge.reasons[0])
  } else if (
    (stage === 'plan' || stage === 'architect') &&
    rd?.plan?.route === 'frontier_plan' &&
    rd.plan.reasons?.length
  ) {
    pushUnique(`Why Frontier is planning: ${rd.plan.reasons[0]}`)
  } else if (
    (stage === 'build' || stage === 'developer') &&
    rd?.pre_build?.reasons?.length
  ) {
    pushUnique(rd.pre_build.reasons[0])
  } else if (
    (stage === 'adversarial_security' || stage === 'adversarial_security_review') &&
    activeRun.review_routing?.adversarial_security_reasons?.length
  ) {
    pushUnique(activeRun.review_routing.adversarial_security_reasons[0])
  }

  // If a rework cycle happened within this run, summarize why we looped back.
  if (activeRun.rework_cycles > 0 && activeRun.rework_events.length > 0) {
    const latestRw = activeRun.rework_events[activeRun.rework_events.length - 1]
    if (latestRw?.summary) {
      pushUnique(`Latest retry trigger: ${latestRw.summary}`)
    }
  }

  return { headline, whyLines: whyLines.slice(0, 3), tone }
}

export function buildRunOutcomeBriefing(run: RunSummary): PlainOutcomeBriefing {
  const status = (run.final_status || '').toLowerCase()
  const prTag = run.pr_number ? `PR #${run.pr_number}` : 'the pull request'
  const detail = cleanReasonPrefix(run.reason || '')

  if (status === 'status:done') {
    return {
      headline: run.pr_number
        ? `Merged ${prTag} into main.`
        : `Completed issue #${run.issue_number}.`,
      detail: detail || 'All automated tests, reviews, and the Merge gate passed.',
      nextStep: 'Moving on to the next ready issue in the queue.',
      tone: 'emerald',
    }
  }

  if (status === 'status:changes-requested') {
    return {
      headline: run.pr_number
        ? `Merge gate requested changes on ${prTag}.`
        : 'Changes were requested before merge.',
      detail:
        detail ||
        'Reviewers found issues that need to be fixed before this PR can be merged.',
      nextStep:
        'Queued for automatic rework — the daemon will pick it up on the next poll to fix these items.',
      tone: 'amber',
    }
  }

  if (status === 'status:ready-for-merge' || status === 'status:ready-for-uat') {
    return {
      headline: run.pr_number
        ? `${prTag} passed all local checks and is ready for Merge review.`
        : 'Passed all local checks and is ready for Merge review.',
      detail: detail || 'Waiting for final Merge gate approval.',
      nextStep: 'Open the PR on GitHub or let the Merge gate finish reviewing it.',
      tone: 'teal',
    }
  }

  if (status === 'status:tracking' || status === 'status:rescoped') {
    return {
      headline: `Broken down into smaller tasks.`,
      detail:
        detail ||
        'This story was larger than a single build pass, so it was split into focused sub-tasks.',
      nextStep: 'The sub-tasks are queued automatically; this parent story stays tracked on the board.',
      tone: 'teal',
    }
  }

  if (status === 'status:blocked') {
    return {
      headline: 'Paused — blocked by a missing prerequisite.',
      detail:
        detail || 'A missing dependency, secret, or external prerequisite stopped this run.',
      nextStep: 'Resolve the blocker on GitHub, then move the issue back to Ready.',
      tone: 'amber',
    }
  }

  if (status === 'status:needs-human') {
    return {
      headline: 'Paused for human review.',
      detail:
        detail || 'The run hit a retry, budget, or escalation guard and needs a quick look.',
      nextStep: 'Inspect the run details or open the PR/issue on GitHub to decide next steps.',
      tone: 'crimson',
    }
  }

  return {
    headline: `Finished with status: ${formatStatusLabel(run.final_status)}.`,
    detail,
    nextStep: '',
    tone: 'slate',
  }
}
