import assert from 'node:assert/strict'
import test from 'node:test'
import { resolvePipelineStageStates } from '../src/format.ts'
import type { ActiveRunState, ActiveStageRecord, RunSummary } from '../src/types.ts'

function makeStage(
  stage: string,
  decision: string,
  overrides: Partial<ActiveStageRecord> = {},
): ActiveStageRecord {
  return {
    role: overrides.role ?? stage,
    stage,
    model: overrides.model ?? 'local/qwen4',
    iteration: overrides.iteration ?? 1,
    decision,
    rework_cycles: overrides.rework_cycles ?? 0,
    usage: overrides.usage ?? {
      prompt_tokens: 100,
      cached_tokens: 0,
      completion_tokens: 50,
      estimated_cost_usd: 0,
    },
    summary: overrides.summary ?? '',
    timestamp: overrides.timestamp ?? '2026-12-31T20:00:00Z',
  }
}

function makeActiveRun(overrides: Partial<ActiveRunState> = {}): ActiveRunState {
  return {
    run_id: 'run-1',
    issue_number: 47,
    issue_title: 'Server KeyVaultStore Trait',
    branch_name: 'factory/issue-47',
    is_rework: false,
    profile: 'local-qwen4',
    current_stage: 'merge',
    rework_cycles: 0,
    max_rework_cycles: 3,
    max_tokens: 2_000_000,
    max_cost_usd: 2.5,
    usage: {
      prompt_tokens: 1000,
      cached_tokens: 0,
      completion_tokens: 200,
      estimated_cost_usd: 0,
    },
    started_at: '2026-12-31T20:00:00Z',
    stages: [],
    rework_events: [],
    ...overrides,
  }
}

function makeRunSummary(overrides: Partial<RunSummary> = {}): RunSummary {
  return {
    run_id: 'run-1',
    issue_number: 47,
    issue_title: 'Server KeyVaultStore Trait',
    is_rework: false,
    final_status: 'status:done',
    branch_name: 'factory/issue-47',
    pr_number: 51,
    pr_url: 'https://github.com/org/repo/pull/51',
    rework_cycles: 0,
    usage: {
      prompt_tokens: 1000,
      cached_tokens: 0,
      completion_tokens: 200,
      estimated_cost_usd: 0,
    },
    reason: 'Approved and merged',
    started_at: '2026-12-31T20:00:00Z',
    finished_at: '2026-12-31T20:20:00Z',
    ...overrides,
  }
}

test('marks Review and Accept as skipped after Frontier Assist jumps to Publish/Merge (explicit skipped_stages)', () => {
  const skipReason =
    'Frontier Build Track: Frontier Assist built and deterministic Test passed — skipping redundant local Review and Accept.'
  const run = makeActiveRun({
    is_rework: true,
    current_stage: 'merge',
    skipped_stages: {
      spec: 'Rework run: skipping Spec.',
      review: skipReason,
      accept: skipReason,
    },
    stages: [
      makeStage('plan', 'proceed'),
      makeStage('build', 'fail'),
      makeStage('fallback_unblock', 'completed', { role: 'fallback_unblock', model: 'frontier/gemini' }),
      makeStage('test', 'pass'),
      makeStage('publish', 'published'),
    ],
  })

  const states = resolvePipelineStageStates(run)
  assert.equal(states.spec.status, 'skipped')
  assert.equal(states.plan.status, 'done')
  assert.equal(states.build.status, 'done')
  assert.equal(states.test.status, 'done')
  assert.equal(states.review.status, 'skipped')
  assert.equal(states.review.skippedReason, skipReason)
  assert.equal(states.accept.status, 'skipped')
  assert.equal(states.accept.skippedReason, skipReason)
  assert.equal(states.publish.status, 'done')
  assert.equal(states.merge.status, 'active')
})

test('marks Review and Accept as skipped structurally after Frontier Assist even without skipped_stages', () => {
  const run = makeActiveRun({
    is_rework: true,
    current_stage: 'merge',
    stages: [
      makeStage('plan', 'proceed'),
      makeStage('fallback_unblock', 'completed', { role: 'fallback_unblock' }),
      makeStage('test', 'pass'),
      makeStage('publish', 'published'),
    ],
  })

  const states = resolvePipelineStageStates(run)
  assert.equal(states.spec.status, 'skipped')
  assert.equal(states.plan.status, 'done')
  assert.equal(states.build.status, 'done')
  assert.equal(states.test.status, 'done')
  assert.equal(states.review.status, 'skipped')
  assert.equal(states.accept.status, 'skipped')
  assert.equal(states.publish.status, 'done')
  assert.equal(states.merge.status, 'active')
})

test('marks Review and Accept as skipped during Publish right after Frontier Assist + Test', () => {
  const run = makeActiveRun({
    current_stage: 'publish',
    stages: [
      makeStage('spec', 'proceed'),
      makeStage('plan', 'proceed'),
      makeStage('fallback_unblock', 'completed', { role: 'fallback_unblock' }),
      makeStage('test', 'pass'),
    ],
  })

  const states = resolvePipelineStageStates(run)
  assert.equal(states.review.status, 'skipped')
  assert.equal(states.accept.status, 'skipped')
  assert.equal(states.publish.status, 'active')
  assert.equal(states.merge.status, 'pending')
})

test('marks Review as skipped rather than failed when earlier-cycle Review rejected before Frontier Assist', () => {
  const run = makeActiveRun({
    current_stage: 'merge',
    rework_cycles: 1,
    stages: [
      makeStage('spec', 'proceed', { rework_cycles: 0 }),
      makeStage('plan', 'proceed', { rework_cycles: 0 }),
      makeStage('build', 'completed', { rework_cycles: 0 }),
      makeStage('test', 'pass', { rework_cycles: 0 }),
      makeStage('code_review', 'reject', { role: 'code_review', rework_cycles: 0 }),
      makeStage('fallback_unblock', 'completed', { role: 'fallback_unblock', rework_cycles: 1 }),
      makeStage('test', 'pass', { rework_cycles: 1 }),
      makeStage('publish', 'published', { rework_cycles: 1 }),
    ],
  })

  const states = resolvePipelineStageStates(run)
  assert.equal(states.review.status, 'skipped')
  assert.equal(states.accept.status, 'skipped')
  assert.equal(states.publish.status, 'done')
  assert.equal(states.merge.status, 'active')
})

test('marks Review and Accept as skipped after Merge self-heal Frontier Assist recovery (same rework_cycles)', () => {
  const run = makeActiveRun({
    current_stage: 'merge',
    rework_cycles: 0,
    stages: [
      makeStage('spec', 'proceed', { rework_cycles: 0 }),
      makeStage('plan', 'proceed', { rework_cycles: 0 }),
      makeStage('build', 'completed', { rework_cycles: 0 }),
      makeStage('test', 'pass', { rework_cycles: 0 }),
      makeStage('code_review', 'approve', { role: 'code_review', rework_cycles: 0 }),
      makeStage('accept', 'accept', { rework_cycles: 0 }),
      makeStage('publish', 'published', { rework_cycles: 0 }),
      makeStage('merge', 'request_changes', { rework_cycles: 0 }),
      makeStage('fallback_unblock', 'completed', { role: 'fallback_unblock', rework_cycles: 0 }),
      makeStage('test', 'pass', { rework_cycles: 0 }),
      makeStage('publish', 'published', { rework_cycles: 0 }),
    ],
  })

  const states = resolvePipelineStageStates(run)
  assert.equal(states.review.status, 'skipped')
  assert.equal(states.accept.status, 'skipped')
  assert.equal(states.publish.status, 'done')
  assert.equal(states.merge.status, 'active')
})

test('does not prematurely mark Review and Accept skipped while Test is still running after Frontier Assist', () => {
  const run = makeActiveRun({
    current_stage: 'test',
    stages: [
      makeStage('spec', 'proceed'),
      makeStage('plan', 'proceed'),
      makeStage('fallback_unblock', 'completed', { role: 'fallback_unblock' }),
    ],
  })

  const states = resolvePipelineStageStates(run)
  assert.equal(states.test.status, 'active')
  assert.equal(states.review.status, 'pending')
  assert.equal(states.accept.status, 'pending')
})

test('marks earlier stages as prior run (not pending or skipped) on a standalone UAT merge run', () => {
  const run = makeActiveRun({
    run_id: 'uat-47',
    is_standalone_uat: true,
    current_stage: 'merge',
    stages: [],
  })

  const states = resolvePipelineStageStates(run)
  assert.equal(states.spec.status, 'prior')
  assert.equal(states.plan.status, 'prior')
  assert.equal(states.build.status, 'prior')
  assert.equal(states.test.status, 'prior')
  assert.equal(states.review.status, 'prior')
  assert.equal(states.accept.status, 'prior')
  assert.equal(states.publish.status, 'done')
  assert.equal(states.merge.status, 'active')
})

test('keeps Review and Accept done when they actually ran after Frontier Assist', () => {
  const run = makeActiveRun({
    current_stage: 'merge',
    stages: [
      makeStage('spec', 'proceed'),
      makeStage('plan', 'proceed'),
      makeStage('fallback_unblock', 'completed', { role: 'fallback_unblock' }),
      makeStage('test', 'pass'),
      makeStage('code_review', 'approve', { role: 'code_review' }),
      makeStage('accept', 'accept'),
      makeStage('publish', 'published'),
    ],
  })

  const states = resolvePipelineStageStates(run)
  assert.equal(states.review.status, 'done')
  assert.equal(states.accept.status, 'done')
  assert.equal(states.publish.status, 'done')
  assert.equal(states.merge.status, 'active')
})

test('preserves skipped steps on completed lastRun summary', () => {
  const lastRun = makeRunSummary({
    is_rework: true,
    final_status: 'status:done',
    skipped_stages: {
      spec: 'Rework run: skipping Spec.',
      review: 'Frontier Build Track: skipping local Review and Accept.',
      accept: 'Frontier Build Track: skipping local Review and Accept.',
    },
  })

  const states = resolvePipelineStageStates(null, lastRun)
  assert.equal(states.spec.status, 'skipped')
  assert.equal(states.plan.status, 'done')
  assert.equal(states.build.status, 'done')
  assert.equal(states.test.status, 'done')
  assert.equal(states.review.status, 'skipped')
  assert.equal(states.accept.status, 'skipped')
  assert.equal(states.publish.status, 'done')
  assert.equal(states.merge.status, 'done')
})

test('retained completed tab never leaves Merge active after Done or Changes requested', () => {
  const runAtMerge = makeActiveRun({
    current_stage: 'merge',
    is_rework: true,
    stages: [
      makeStage('plan', 'proceed'),
      makeStage('build', 'completed'),
      makeStage('test', 'pass'),
      makeStage('publish', 'published'),
    ],
  })

  // Still running -> merge is active
  assert.equal(resolvePipelineStageStates(runAtMerge).merge.status, 'active')

  // Completed with status:done -> merge transitions to done/merged
  const doneStates = resolvePipelineStageStates(runAtMerge, null, {
    summary: makeRunSummary({ final_status: 'status:done' }),
  })
  assert.equal(doneStates.merge.status, 'done')
  assert.equal(doneStates.merge.lastDecision, 'merged')

  // Completed with status:changes-requested -> merge transitions to failed/request_changes
  const changesStates = resolvePipelineStageStates(runAtMerge, null, {
    summary: makeRunSummary({ final_status: 'status:changes-requested' }),
  })
  assert.equal(changesStates.merge.status, 'failed')
  assert.equal(changesStates.merge.lastDecision, 'request_changes')

  // Completed with error -> merge transitions to failed/error
  const errStates = resolvePipelineStageStates(runAtMerge, null, {
    error: 'Provider timed out',
  })
  assert.equal(errStates.merge.status, 'failed')
  assert.equal(errStates.merge.lastDecision, 'error')
})
