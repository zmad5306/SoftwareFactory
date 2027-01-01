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

test('initial pass for a standard issue describes the pass and active stage', () => {
  const res = buildIterationSummary(makeActiveRun({ current_stage: 'build' }))
  assert.equal(res.badge, 'Initial pass')
  assert.equal(res.tone, 'cobalt')
  assert.equal(res.hasReworkDetail, false)
  assert.equal(res.sentence, 'Initial pass for issue #42 — implementing the changes locally.')
})

test('initial pass for a sub-task split from a parent story references the parent', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      issue_number: 51,
      split_from: 40,
      current_stage: 'plan',
      active_tier: 'frontier',
    }),
  )
  assert.equal(res.badge, 'Initial pass')
  assert.equal(
    res.sentence,
    'Initial pass for issue #51 (sub-task split from story #40) — designing the implementation plan with Frontier.',
  )
})

test('initial pass for a new follow-up issue from final Frontier story checks explains its origin', () => {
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
  assert.equal(
    res.sentence,
    'Initial pass for new issue #58 (from final Frontier story checks on #40) — implementing the changes locally.',
  )
})

test('in-run rework after Test failure explains that automated tests failed', () => {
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
  assert.equal(
    res.sentence,
    'Reworking issue #42 because the automated tests failed (pytest failed (exit 1) — AssertionError in test_oauth_refresh).',
  )
})

test('in-run rework after Accept rejection explains acceptance criteria were not met', () => {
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
  assert.equal(
    res.sentence,
    "Reworking issue #42 because it didn't meet acceptance criteria (Missing retry backoff when upstream returns 429).",
  )
})

test('reworking a follow-up issue from final Frontier story checks combines origin and gate reason', () => {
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
  assert.equal(
    res.sentence,
    'Re-running tests for new issue #58 (from final Frontier story checks on #40) after reworking because code review requested changes (Guard null vault pointer before dereference).',
  )
})

test('PR rework from final Merge gate explains Merge gate changes requested and summary', () => {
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
  assert.equal(
    res.sentence,
    'Reworking issue #42 (PR #91) because final Merge gate requested changes on PR #91: Handle empty token state in refresh flow.',
  )
})

test('PR rework from CI failure explains GitHub CI checks failed', () => {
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
  assert.match(res.sentence, /GitHub CI checks failed on PR #91/)
})

test('Frontier assist explains why it stepped in', () => {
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
  assert.equal(
    res.sentence,
    'Frontier assist stepped in on issue #42 because local lint checks failed (ruff failed (exit 1)).',
  )
})

test('parent story final Frontier checks stage names the parent story', () => {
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
  assert.equal(
    res.sentence,
    'Running final Frontier story checks on parent story #40 after completing #58.',
  )
})

test('standalone Merge gate run explains it is running final Merge gate checks', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      run_id: 'uat-42-20270101T151000Z-def456',
      is_standalone_uat: true,
      existing_pr_number: 91,
      current_stage: 'merge',
    }),
  )
  assert.equal(res.badge, 'Merge gate')
  assert.equal(res.sentence, 'Running final Merge gate checks on PR #91 for issue #42.')
})

test('retry pass after prior stopped runs indicates attempt number', () => {
  const res = buildIterationSummary(
    makeActiveRun({
      prior_run_count: 1,
      current_stage: 'spec',
    }),
  )
  assert.equal(res.badge, 'Retry pass')
  assert.equal(res.tone, 'amber')
  assert.equal(res.sentence, 'Retrying issue #42 (run #2) — checking requirements and scope.')
})
