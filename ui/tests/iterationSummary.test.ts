import assert from 'node:assert/strict'
import test from 'node:test'
import { buildIterationSummary } from '../src/format.ts'
import type { ActiveRunState } from '../src/types.ts'

function makeActiveRun(overrides: Partial<ActiveRunState> = {}): ActiveRunState {
  return {
    run_id: 'issue-42-20270101T150000Z-abc123',
    issue_number: 42,
    issue_title: 'Add OAuth token refresh',
    branch_name: 'vibefab/issue-42-oauth-refresh',
    is_rework: false,
    profile: 'local-qwen4',
    current_stage: 'build',
    active_tier: 'local',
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
    started_at: '2027-01-01T15:00:00Z',
    stages: [],
    rework_events: [],
    ...overrides,
  }
}

test('initial pass for a standard issue describes the active stage concisely', () => {
  const res = buildIterationSummary(makeActiveRun({ current_stage: 'build' }))
  assert.equal(res.badge, 'Initial pass')
  assert.equal(res.tone, 'cobalt')
  assert.equal(res.hasReworkDetail, false)
  assert.equal(res.sentence, 'Implementing changes locally.')
})

test('initial pass for a sub-task stays concise without repeating issue or parent header metadata', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      issue_number: 51,
      split_from: 40,
      current_stage: 'plan',
      active_tier: 'frontier',
    }),
  )
  assert.equal(res.badge, 'Initial pass')
  assert.equal(res.sentence, 'Planning with Frontier.')
})

test('initial pass for a follow-up issue from final story checks notes its origin concisely', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      issue_number: 58,
      split_from: 40,
      is_parent_acceptance_followup: true,
      current_stage: 'build',
    }),
  )
  assert.equal(res.badge, 'Story follow-up')
  assert.equal(res.tone, 'teal')
  assert.equal(res.sentence, 'Follow-up from story #40 — implementing changes locally.')
})

test('in-run build retry for failed lint checks is concise without raw compiler output', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      issue_number: 39,
      split_from: 15,
      current_stage: 'build',
      rework_events: [
        {
          rework_cycles: 0,
          dev_retry_cycles: 1,
          is_dev_retry: true,
          rejecting_gate: 'build_verification',
          summary: 'lint failed (exit 101) — error: unused import: `Signer`',
          feedback: 'Command `cargo clippy` failed (exit 101)',
          timestamp: '2027-01-01T15:05:00Z',
        },
      ],
    }),
  )
  assert.equal(res.badge, 'Build retry · Lint')
  assert.equal(res.tone, 'amber')
  assert.equal(res.hasReworkDetail, true)
  assert.equal(res.sentence, 'Fixing failed lint checks.')
})

test('resolved build lint retry does not carry over once the run moves on to Review', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      issue_number: 39,
      split_from: 15,
      current_stage: 'review',
      rework_events: [
        {
          rework_cycles: 0,
          dev_retry_cycles: 1,
          is_dev_retry: true,
          rejecting_gate: 'build_verification',
          summary: 'lint failed (exit 101) — error: unused import: `Signer`',
          feedback: 'Command `cargo clippy` failed (exit 101)',
          timestamp: '2027-01-01T15:05:00Z',
        },
      ],
    }),
  )
  assert.equal(res.badge, 'Initial pass')
  assert.equal(res.tone, 'cobalt')
  assert.equal(res.hasReworkDetail, false)
  assert.equal(res.sentence, 'Reviewing changes.')
})

test('in-run rework after Test failure states it is fixing failed tests', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      current_stage: 'build',
      rework_cycles: 1,
      rework_events: [
        {
          rework_cycles: 1,
          rejecting_gate: 'test',
          summary: 'pytest failed (exit 1) — AssertionError in test_oauth_refresh',
          feedback: 'Command `pytest` failed (exit 1)',
          timestamp: '2027-01-01T15:05:00Z',
        },
      ],
    }),
  )
  assert.equal(res.badge, 'Rework · Tests')
  assert.equal(res.tone, 'amber')
  assert.equal(res.hasReworkDetail, true)
  assert.equal(res.sentence, 'Fixing failed tests.')
})

test('in-run rework after Accept rejection states it is addressing acceptance feedback', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      current_stage: 'build',
      rework_cycles: 1,
      rework_events: [
        {
          rework_cycles: 1,
          rejecting_gate: 'accept',
          summary: 'Missing retry backoff when upstream returns 429',
          feedback: '[Accept Rejected]\nMissing retry backoff when upstream returns 429',
          timestamp: '2027-01-01T15:06:00Z',
        },
      ],
    }),
  )
  assert.equal(res.badge, 'Rework · Acceptance')
  assert.equal(res.sentence, 'Addressing acceptance feedback.')
})

test('re-running tests after code review rework explains concisely', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      issue_number: 58,
      split_from: 40,
      is_parent_acceptance_followup: true,
      current_stage: 'test',
      rework_cycles: 1,
      rework_events: [
        {
          rework_cycles: 1,
          rejecting_gate: 'review',
          summary: 'Guard null vault pointer before dereference',
          feedback: '[code_review Rejected] Guard null vault pointer',
          timestamp: '2027-01-01T15:07:00Z',
        },
      ],
    }),
  )
  assert.equal(res.badge, 'Rework · Review')
  assert.equal(res.sentence, 'Re-running tests after review fixes.')
})

test('PR rework from final Merge gate explains concisely without duplicating PR details', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      is_rework: true,
      existing_pr_number: 91,
      rework_source: 'merge_gate',
      rework_reason_summary: 'Handle empty token state in refresh flow.',
      current_stage: 'build',
    }),
  )
  assert.equal(res.badge, 'Rework · Merge gate')
  assert.equal(res.tone, 'amber')
  assert.equal(res.hasReworkDetail, true)
  assert.equal(res.sentence, 'Addressing Merge gate feedback on PR #91.')
})

test('PR rework from CI failure states it is fixing failed CI checks', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      is_rework: true,
      existing_pr_number: 91,
      rework_source: 'ci_failed',
      rework_reason_summary: 'Local Auto-Merge blocked: GitHub CI check(s) failed on PR #91 (lint, pytest).',
      current_stage: 'plan',
    }),
  )
  assert.equal(res.badge, 'Rework · CI')
  assert.equal(res.sentence, 'Fixing failed CI checks on PR #91.')
})

test('Frontier assist states concisely what it is fixing', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      current_stage: 'fallback_unblock',
      rework_events: [
        {
          rework_cycles: 0,
          dev_retry_cycles: 3,
          is_dev_retry: true,
          rejecting_gate: 'build_verification',
          summary: 'ruff failed (exit 1)',
          feedback: 'Command `ruff` failed (exit 1)',
          timestamp: '2027-01-01T15:09:00Z',
        },
      ],
    }),
  )
  assert.equal(res.badge, 'Frontier assist')
  assert.equal(res.sentence, 'Frontier assist fixing failed lint checks.')
})

test('parent story final story checks stage names the parent story concisely', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      issue_number: 58,
      split_from: 40,
      current_stage: 'parent_accept',
      parent_accept_issue_number: 40,
    }),
  )
  assert.equal(res.badge, 'Story checks')
  assert.equal(res.tone, 'teal')
  assert.equal(res.sentence, 'Running final story checks on #40.')
})

test('standalone Merge gate run states it is running Merge gate checks', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      run_id: 'uat-42-20270101T151000Z-def456',
      is_standalone_uat: true,
      existing_pr_number: 91,
      current_stage: 'merge',
    }),
  )
  assert.equal(res.badge, 'Merge gate')
  assert.equal(res.sentence, 'Running Merge gate checks on PR #91.')
})

test('retry pass after prior stopped runs indicates attempt number concisely', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      prior_run_count: 1,
      current_stage: 'spec',
    }),
  )
  assert.equal(res.badge, 'Retry pass')
  assert.equal(res.tone, 'amber')
  assert.equal(res.sentence, 'Attempt #2 — checking requirements.')
})
