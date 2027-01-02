export type IssueBucket =
  | 'changes_requested'
  | 'ready_eligible'
  | 'waiting_on_dependencies'
  | 'in_progress'
  | 'ready_for_merge'
  | 'blocked'
  | 'needs_human'
  | 'done'
  | 'untracked'

export interface TokenUsage {
  prompt_tokens: number
  cached_tokens: number
  completion_tokens: number
  estimated_cost_usd: number
}

export interface ThroughputStats {
  avg_tokens_per_second: number
  max_tokens_per_second: number
  generation_seconds: number
  timed_completion_tokens: number
  samples: number
}

export interface IssueThroughput extends ThroughputStats {
  issue_number?: number
  latest_avg_tokens_per_second: number
  latest_max_tokens_per_second: number
  run_count: number
}

export interface LiveThroughputState {
  current_tps: number
  last_tps: number
  avg_tps: number
  max_tps: number
  streaming_state: 'idle' | 'prefill' | 'generating'
  generation_seconds: number
  timed_completion_tokens: number
  samples: number
  recent_points: number[]
}

export interface PullRequestBrief {
  number: number
  title: string
  head_branch: string
  base_branch: string
  html_url: string
  state: string
  comment_count?: number
}

export interface RunBrief {
  run_id: string
  final_status: string
  is_rework: boolean
  rework_cycles: number
  total_tokens: number
  cached_tokens: number
  estimated_cost_usd: number
  avg_tokens_per_second?: number
  max_tokens_per_second?: number
  pr_number: number | null
  pr_url: string
  reason: string
  started_at: string
  finished_at: string
}

export interface IssueUATOverrides {
  provider: string | null
  model: string | null
  effort: string | null
  skill: string | null
}

export interface BoardSubIssue {
  number: number
  title: string
  state: 'open' | 'closed'
  status_label: string | null
  bucket: IssueBucket
  priority: 'P0' | 'P1' | 'P2' | 'P3'
  existing_pr?: PullRequestBrief | null
}

export interface BoardSubIssueProgress {
  done: number
  in_progress: number
  ready_for_merge: number
  changes_requested: number
  blocked: number
  needs_human: number
  ready: number
  waiting: number
  total: number
}

export interface BoardIssue {
  number: number
  title: string
  state: 'open' | 'closed'
  labels: string[]
  status_label: string | null
  bucket: IssueBucket
  priority: 'P0' | 'P1' | 'P2' | 'P3'
  priority_rank: number
  queue_position: number | null
  depends_on: number[]
  unmet_dependencies: number[]
  dependents: number[]
  split_from?: number | null
  is_parent_acceptance_followup?: boolean
  sub_issues?: BoardSubIssue[]
  sub_issue_progress?: BoardSubIssueProgress | null
  acceptance_criteria_count: number
  uat_overrides?: IssueUATOverrides | null
  html_url: string
  existing_pr: PullRequestBrief | null
  reason: string
  latest_run: RunBrief | null
  throughput?: IssueThroughput | null
}

export interface DagEdge {
  from: number
  to: number
  satisfied: boolean
}

export interface BoardPayload {
  issues: BoardIssue[]
  edges: DagEdge[]
  queue_order: number[]
  counts: Record<IssueBucket, number>
  totals: {
    open_issues: number
    eligible_count: number
    blocked_or_human: number
    waiting_on_deps: number
    recent_runs: number
    total_tokens: number
    total_cost_usd: number
    avg_tokens_per_second?: number
    max_tokens_per_second?: number
  }
  fetched_at?: string
  stale?: boolean
}

export interface IssueComment {
  id: number
  author: string
  body: string
  created_at: string
  is_factory_status?: boolean
}

export interface IssueDetail {
  number: number
  title: string
  body: string
  state: 'open' | 'closed'
  labels: string[]
  status_label: string | null
  priority: string
  html_url: string
  acceptance_criteria: string[]
  uat_overrides?: IssueUATOverrides | null
  dependencies: {
    number: number
    title: string
    state: string
    status_label: string | null
    satisfied: boolean
  }[]
  dependents: {
    number: number
    title: string
    state: string
    status_label: string | null
  }[]
  comments: IssueComment[]
  existing_pr: (PullRequestBrief & { body: string; comments: IssueComment[] }) | null
  latest_ui_verification?: UIVerificationReport | null
  throughput?: IssueThroughput | null
  runs: RunSummary[]
}

export interface ActiveStageRecord {
  role: string
  stage: string
  model: string
  iteration: number
  decision: string
  rework_cycles: number
  usage: TokenUsage
  summary: string
  timestamp: string
}

export interface SlowTestEntry {
  test: string
  duration_seconds: number
  runner?: string
  threshold_seconds?: number
  stalled?: boolean
}

export interface QaCommandProgress {
  name: string
  command: string
  status: 'running' | 'passed' | 'failed'
  exit_code: number | null
  duration_seconds: number | null
  hygiene_warnings?: string[]
  slow_tests?: SlowTestEntry[]
}

export interface ReviewRoutingLive {
  reviewers: string[]
  protected_paths_hit: string[]
  reasons: Record<string, string>
  adversarial_security_required?: boolean
  adversarial_security_paths_hit?: string[]
  adversarial_security_reasons?: string[]
}

export interface IntegrityViolation {
  kind: 'conformance_carve_out' | 'production_stub' | string
  severity: 'critical' | 'major' | string
  file: string
  line?: number | null
  symbol?: string
  message: string
  snippet?: string
}

export interface IntegrityCheckReport {
  passed: boolean
  checked_files: string[]
  conformance_files_checked: string[]
  violations: IntegrityViolation[]
  summary: string
}

export type ExecutionTier = 'local' | 'frontier' | 'deterministic'

export type ProvenanceBadge =
  | 'local_only'
  | 'frontier_planned'
  | 'frontier_merged'
  | 'frontier_unblocked'
  | 'frontier_rescoped'
  | 'frontier_security_audited'

export type PlanRoute = 'local_plan' | 'frontier_plan'

export type PreBuildRoute =
  | 'local_build'
  | 'multi_step_local_build'
  | 'auto_split'
  | 'frontier_build_escape'
  | 'needs_human'

export type PreMergeRoute = 'local_auto_merge' | 'frontier_merge'
export type RouterRiskLevel = 'low' | 'medium' | 'high'
export type RouterFrontierTier = 'none' | 'fast' | 'standard' | 'deep'

export interface PlanRouteDecision {
  route: PlanRoute
  risk_level: RouterRiskLevel
  frontier_tier: RouterFrontierTier
  resolved_model: string
  resolved_effort: string
  reasons: string[]
  matched_paths?: string[]
  matched_risk_signals?: string[]
  prior_failed_local_runs?: number
  is_rework?: boolean
}

export interface PreBuildRouteDecision {
  route: PreBuildRoute
  complexity_score: number
  risk_level: RouterRiskLevel
  frontier_tier: RouterFrontierTier
  resolved_model: string
  resolved_effort: string
  consolidated_adversarial_security: boolean
  reasons: string[]
  planned_files?: number
  subsystems?: string[]
  estimated_loc?: number
  split_depth?: number
  build_steps_count?: number
}

export interface PreMergeRouteDecision {
  route: PreMergeRoute
  complexity_score: number
  risk_level: RouterRiskLevel
  frontier_tier: RouterFrontierTier
  resolved_model: string
  resolved_effort: string
  consolidated_adversarial_security: boolean
  reasons: string[]
  diff_loc?: number
  changed_files_count?: number
  rework_cycles?: number
  merge_round?: number
}

export interface RunRouterDecisions {
  plan?: PlanRouteDecision | null
  pre_build: PreBuildRouteDecision | null
  pre_merge: PreMergeRouteDecision | null
}

export interface RunProvenance {
  local_calls: number
  frontier_calls: number
  deterministic_calls?: number
  frontier_calls_by_purpose: {
    plan?: number
    fallback_unblock: number
    adversarial_security?: number
    merge: number
    rescope: number
  }
  local_uncached_tokens: number
  frontier_uncached_tokens: number
  local_total_tokens?: number
  frontier_total_tokens?: number
  local_cost_usd?: number
  frontier_cost_usd?: number
  local_share_pct: number
  frontier_share_pct: number
  used_frontier_plan?: boolean
  used_fallback_unblock: boolean
  used_adversarial_security?: boolean
  used_frontier_merge?: boolean
  used_frontier_rescope?: boolean
  local_models?: string[]
  frontier_models: string[]
  badge: ProvenanceBadge
}

export interface ProvenanceSummary {
  total_runs: number
  local_only_runs: number
  frontier_planned_runs?: number
  fallback_unblocked_runs: number
  adversarial_security_runs?: number
  frontier_merged_runs: number
  frontier_rescoped_runs?: number
  local_calls: number
  frontier_calls: number
  deterministic_calls?: number
  frontier_calls_by_purpose: {
    plan?: number
    fallback_unblock: number
    adversarial_security?: number
    merge: number
    rescope: number
  }
  local_uncached_tokens: number
  frontier_uncached_tokens: number
  local_share_pct: number
  frontier_share_pct: number
  local_only_pct: number
}

export interface LiveActivityItem {
  kind:
    | 'prep'
    | 'llm'
    | 'tool'
    | 'check'
    | 'qa'
    | 'routing'
    | 'repair'
    | 'stage'
    | 'rework'
    | 'frontier'
  role: string
  label: string
  detail?: string
  status: 'running' | 'ok' | 'warn' | 'error'
  elapsed_seconds?: number
  tokens?: number
  tokens_per_second?: number | null
  timestamp: string
}

export interface BuildStepProgress {
  step_id: string
  title: string
  index: number
  total: number
  status: 'pending' | 'active' | 'completed' | 'failed'
}

export interface ActiveBuildStepInfo {
  step_id: string
  step_index: number
  total_steps: number
  title: string
  status: string
  retry_cycle?: number
}

export interface ActiveRunState {
  run_id: string
  issue_number: number
  issue_title: string
  branch_name: string
  is_rework: boolean
  is_standalone_uat?: boolean
  pr_number?: number | null
  pr_url?: string
  existing_pr_number?: number | null
  split_from?: number | null
  is_parent_acceptance_followup?: boolean
  prior_run_count?: number
  rework_source?: 'merge_gate' | 'ci_failed' | 'parent_acceptance' | 'human_review' | '' | string
  rework_reason_summary?: string
  rework_reason_detail?: string
  parent_accept_issue_number?: number | null
  parent_accept_issue_title?: string
  iteration_summary?: string
  profile: string
  sandbox_backend?: 'worktree' | 'docker' | 'podman' | string
  sandbox_services?: string[]
  current_stage: string
  current_phase?: string
  current_action?: string
  current_step?: number
  max_steps?: number
  active_model?: string
  active_tier?: ExecutionTier
  fallback_reason?: string
  rework_cycles: number
  dev_retry_cycles?: number
  stagnant_cycles?: number
  max_rework_cycles: number
  max_stagnant_cycles?: number
  max_wall_time_seconds?: number
  max_tokens: number
  max_cost_usd: number
  usage: TokenUsage
  throughput?: LiveThroughputState
  provenance?: RunProvenance
  started_at: string
  stage_started_at?: string
  action_started_at?: string
  last_activity_at?: string
  dev_commands?: QaCommandProgress[]
  qa_commands?: QaCommandProgress[]
  build_steps?: BuildStepProgress[]
  active_build_step?: ActiveBuildStepInfo | null
  integrity_guard?: IntegrityCheckReport | null
  review_routing?: ReviewRoutingLive | null
  router_decisions?: RunRouterDecisions | null
  activities?: LiveActivityItem[]
  stages: ActiveStageRecord[]
  skipped_stages?: Record<string, string>
  paused?: boolean
  pause_requested?: boolean
  paused_at?: string | null
  paused_reason?: string
  paused_stage?: string
  paused_detail?: string
  total_paused_seconds?: number
  rework_events: {
    rework_cycles: number
    dev_retry_cycles?: number
    is_dev_retry?: boolean
    stagnant_cycles?: number
    made_progress?: boolean
    rejecting_gate: string
    summary?: string
    feedback: string
    timestamp: string
  }[]
}

export interface PausedRunInfo {
  run_id: string
  issue_number: number | null
  stage: string
  detail: string
  paused_at: string
  individually_paused?: boolean
}

export interface FactoryPauseState {
  paused: boolean
  state: 'active' | 'pausing' | 'paused'
  paused_at: string | null
  reason: string
  paused_run_ids: string[]
  run_pause_requested_ids?: string[]
  pausing_run_ids?: string[]
  paused_count: number
  active_count: number
  in_flight_count: number
  waiting_runs: PausedRunInfo[]
}

export interface DaemonState {
  running: boolean
  paused?: boolean
  interval_seconds: number
  profile: string
  polls: number
  completed_runs: number
  started_at: string | null
  next_poll_at: string | null
}

export interface LogEntry {
  type?: string
  timestamp: string
  level: string
  logger: string
  message: string
  run_id: string | null
  issue_number?: number | null
}

export interface RunSummary {
  run_id: string
  target_repo?: string
  issue_number: number
  issue_title: string
  is_rework: boolean
  final_status: string
  branch_name: string
  pr_number: number | null
  pr_url: string
  rework_cycles: number
  usage: TokenUsage
  throughput?: ThroughputStats
  reason: string
  started_at: string
  finished_at: string
  sandbox_backend?: 'worktree' | 'docker' | 'podman' | string
  sandbox_services?: string[]
  has_diff?: boolean
  has_ui_verification?: boolean
  provenance?: RunProvenance
  router_decisions?: RunRouterDecisions | null
  skipped_stages?: Record<string, string>
}

export interface RunsListPayload {
  runs: RunSummary[]
  provenance_summary?: ProvenanceSummary
  throughput_summary?: IssueThroughput | null
  scope?: string
  target_repo?: string
}

export interface SchedulerStatus {
  admit_local: boolean
  admit_non_gpu: boolean
  available_slots: number
  available_local_slots: number
  bottleneck:
    | 'disabled'
    | 'max_parallel'
    | 'local_llm_slots'
    | 'gpu_util'
    | 'vram'
    | 'cpu'
    | 'ram'
    | 'cooldown'
    | null
  reason: string
  rolling_gpu_pct: number | null
  gpu_vram_pct: number | null
  rolling_cpu_pct: number | null
  ram_pct: number | null
  sample_count: number
  window_seconds: number
  active_runs: number
  active_local_llm_workers: number
  max_parallel_issues: number
  max_local_llm_workers: number
  cooldown_remaining_seconds: number
  has_gpu: boolean
}

export interface CompletedMonitorRun {
  run_id: string
  run: ActiveRunState
  summary?: RunSummary
  error?: string
  finished_at: string
}

export interface RuntimeState {
  worker_state: 'idle' | 'running'
  pause?: FactoryPauseState
  active_run: ActiveRunState | null
  active_runs?: ActiveRunState[]
  max_parallel_issues?: number
  scheduler_status?: SchedulerStatus | null
  last_run: RunSummary | null
  last_error: string | null
  daemon: DaemonState
  recent_logs: LogEntry[]
  unread_notifications?: number
}

/** Normalize multi-run payload with fallback compatibility for legacy single `active_run`. */
export function getActiveRuns(runtime: RuntimeState | null | undefined): ActiveRunState[] {
  if (!runtime) return []
  if (Array.isArray(runtime.active_runs)) {
    return runtime.active_runs
  }
  return runtime.active_run ? [runtime.active_run] : []
}

export interface NotificationDeliveryResult {
  channel: string
  target?: string
  ok: boolean
  status_code?: number
  error?: string | null
}

export interface NotificationItem {
  id: number
  kind: 'needs_human' | 'blocked' | 'run_error' | 'test' | string
  severity: 'urgent' | 'warning' | 'info' | string
  target_repo: string
  issue_number: number | null
  issue_title: string
  run_id: string
  title: string
  message: string
  issue_url: string
  pr_url: string
  acknowledged: boolean
  acknowledged_at: string | null
  delivery_results: NotificationDeliveryResult[]
  created_at: string
}

export interface NotificationsPayload {
  notifications: NotificationItem[]
  unread_count: number
  latest_id: number
  scope: string
  target_repo: string
}

export interface NotificationWebhookSetting {
  name: string
  enabled: boolean
  format: 'generic' | 'slack' | 'discord'
  has_url: boolean
  url_preview?: string
  url_env?: string | null
  url_env_set?: boolean
}

export interface NotificationSettings {
  enabled: boolean
  dashboard_url: string
  events: {
    needs_human: boolean
    blocked: boolean
    run_error: boolean
  }
  ntfy: {
    enabled: boolean
    server_url: string
    topic: string
    priority: 'min' | 'low' | 'default' | 'high' | 'urgent'
    tags: string[]
    token_env: string
    has_token: boolean
    token_from_env?: boolean
  }
  pushover: {
    enabled: boolean
    priority: number
    sound: string
    user_key_env: string
    api_token_env: string
    has_user_key: boolean
    has_api_token: boolean
  }
  webhooks: NotificationWebhookSetting[]
}

export interface TestNotificationResponse {
  notification: NotificationItem
  delivery_results: NotificationDeliveryResult[]
  unread_count: number
}

export interface ExternalUATOverview {
  enabled: boolean
  provider: string
  model: string
  effort: string
  skill: string | null
  run_inline: boolean
  run_in_daemon: boolean
  auto_merge: boolean
  merge_method: string
  available_providers: string[]
}

export interface GitHubAuthStatus {
  mode: 'app' | 'token' | 'demo' | 'unconfigured' | string
  configured_mode?: 'auto' | 'app' | 'token' | string
  app_configured: boolean
  stored_in_state?: boolean
  token_available: boolean
  user_login?: string | null
  app_id: string | null
  client_id?: string | null
  app_slug: string | null
  app_name: string | null
  app_owner?: string | null
  app_html_url: string | null
  install_url: string | null
  private_key_path?: string | null
  installation_id: number | null
  installation_ok: boolean | null
  installations_count?: number | null
  permissions?: Record<string, string>
  source: string
  bot_name: string
  bot_email: string
  webhook_configured: boolean
  webhook_auto_run: boolean
  webhook_endpoint: string
  target_repo: string | null
  error: string | null
}

export interface ManifestStartResponse {
  action_url: string
  manifest: Record<string, unknown>
  manifest_json: string
  state: string
  redirect_url: string
}

export interface ProfileSummary {
  default_model: string
  build_model: string
  models: string[]
  api_base?: string | null
}

export interface SandboxOverview {
  backend: 'worktree' | 'docker' | 'podman' | string
  allowed_backends: string[]
  allow_custom_dockerfile: boolean
  image: string
  dockerfile: string
  network: string
  xvfb: boolean
  cpus: number
  memory: string
  pids_limit: number
  ui_verification_enabled: boolean
  ui_verification_mode: 'web' | 'desktop' | string
}

export interface UIVerificationScreenshot {
  filename: string
  label?: string
  route?: string
  viewport?: string
  width?: number | null
  height?: number | null
  relative_path?: string
  url?: string
}

export interface UIRouteProbeResult {
  route: string
  url?: string
  viewport?: string
  width: number
  height: number
  http_status?: number | null
  title?: string
  console_errors: string[]
  page_errors: string[]
  broken_images: string[]
  has_horizontal_overflow: boolean
  screenshot?: string | null
  passed: boolean
  error?: string
}

export interface UIVerificationReport {
  run_id?: string
  enabled: boolean
  executed: boolean
  skipped_reason?: string
  mode: 'web' | 'desktop' | string
  backend: 'worktree' | 'docker' | 'podman' | string
  passed: boolean
  summary: string
  url?: string
  routes_checked: UIRouteProbeResult[]
  console_errors: string[]
  page_errors: string[]
  failures: string[]
  screenshots: UIVerificationScreenshot[]
  duration_seconds: number
  created_at?: string
}

export interface FactoryHealthAlert {
  id: string
  severity: 'warning' | 'critical'
  category: 'factory_bug' | 'efficiency' | 'infra' | 'sandbox_tooling'
  title: string
  plain_english_summary: string
  suggested_fix: string
  occurrences: number
  affected_issues: number[]
  run_ids: string[]
  missing_items?: string[]
  pr_number?: number | null
  pr_url?: string
  action_kind?: '' | 'open_pr' | 'resolve_block'
}

export interface FactoryHealthReport {
  status: 'healthy' | 'warning' | 'critical'
  summary: string
  analyzed_runs: number
  alerts: FactoryHealthAlert[]
}

export type SummaryKind =
  | 'issue_description'
  | 'issue_comment'
  | 'pr_comment'
  | 'run_reason'
  | 'stage_output'
  | 'transcript'
  | 'rework_feedback'
  | 'review_findings'
  | 'qa_output'
  | 'audit_summary'
  | 'audit_finding'
  | 'refinement_story'
  | 'refinement_prose'
  | 'notification'
  | 'generic'

export interface SummarizerStatus {
  enabled: boolean
  model: string
  defer_when_worker_busy: boolean
  prompt_version?: string
}

export type HumanSummaryStatus =
  | 'ready'
  | 'passthrough'
  | 'missing'
  | 'deferred'
  | 'disabled'
  | 'error'

export interface HumanSummaryResult {
  cache_key: string
  status: HumanSummaryStatus
  summary: string
  bullets: string[]
  fallback: string
  fallback_bullets: string[]
  model: string
  cached: boolean
  worker_busy?: boolean
  error?: string
}

export interface HumanSummaryLookupResponse {
  items: Record<string, HumanSummaryResult>
  worker_busy: boolean
  summarizer: SummarizerStatus
}

export interface OverviewPayload {
  target_repo: string
  default_branch: string
  repos_dir?: string | null
  demo_mode: boolean
  active_profile: string
  available_profiles: string[]
  profiles?: Record<string, ProfileSummary>
  poll_interval_seconds: number
  guardrails: {
    max_rework_cycles: number
    max_stagnant_cycles?: number
    max_consecutive_same_local_failures?: number
    max_wall_time_seconds?: number
    max_tokens_per_issue: number
    max_cost_usd_per_issue: number
    command_timeout_seconds: number
  }
  sandbox?: SandboxOverview
  router?: {
    enabled: boolean
    local_max_files: number
    local_max_subsystems: number
    local_max_estimated_loc: number
    auto_split_oversized: boolean
    max_split_depth: number
    allow_frontier_build_escape: boolean
    max_frontier_builds_per_day: number
    local_auto_merge_enabled: boolean
    local_auto_merge_max_loc: number
    local_auto_merge_max_files: number
    local_auto_merge_max_rework_cycles: number
    consolidate_adversarial_and_merge: boolean
    skip_frontier_test_rerun_when_verified: boolean
    escalate_tier_on_retry: boolean
    merge_max_tier?: 'fast' | 'standard' | 'deep'
    child_pr_max_merge_tier?: 'fast' | 'standard' | 'deep'
  }
  external_uat?: ExternalUATOverview
  block_resolver?: {
    enabled: boolean
    provider: string
    model: string
    effort: string
    run_in_daemon: boolean
    max_attempts_per_issue: number
    max_daily_resolutions: number
  }
  fallback?: {
    enabled: boolean
    provider: string
    model: string
    effort: string
    trigger_after_build_retries: number
    max_attempts_per_issue: number
  }
  summarizer?: SummarizerStatus
  roles: Record<string, { model: string; max_tool_steps: number; max_tokens: number }>
  factory_health?: FactoryHealthReport
  provenance_summary?: ProvenanceSummary
  github_auth?: GitHubAuthStatus
  notifications?: NotificationSettings
  runtime: RuntimeState
}

export interface RepoEntry {
  full_name: string
  default_branch: string
  source: 'local' | 'config' | 'github' | 'github_app' | 'custom' | string
  local_path: string | null
  has_factory_yml: boolean
  repo_config_file?: string | null
  has_agents_md: boolean
  has_uat_skill?: boolean
  active: boolean
  removable: boolean
}

export interface ReposPayload {
  repos_dir: string | null
  repos_dir_exists: boolean
  active_repo: string
  default_branch: string
  repos: RepoEntry[]
}

export interface GitHubRepoEntry {
  full_name: string
  default_branch: string
  private: boolean
  description: string
  updated_at: string
  html_url: string
  installation_id?: number
  source: string
}

export interface RoleEventSummary {
  id: number
  run_id: string
  role: string
  effective_role?: string
  tier?: ExecutionTier
  model: string
  iteration: number
  decision: string
  prompt_tokens: number
  cached_tokens: number
  completion_tokens: number
  total_tokens: number
  uncached_tokens?: number
  estimated_cost_usd: number
  created_at: string
  structured_output: Record<string, unknown>
  transcript_length: number
}

export interface RoleEventArtifact extends RoleEventSummary {
  transcript: { role?: string; content?: string; tool_calls?: unknown }[]
}

export interface RunDetailPayload {
  run: RunSummary
  provenance?: RunProvenance
  router_decisions?: RunRouterDecisions | null
  has_diff: boolean
  has_ui_verification?: boolean
  ui_verification?: UIVerificationReport | null
  events: RoleEventSummary[]
}

export type StreamEvent = {
  type: string
  timestamp?: string
  [key: string]: unknown
}

// ------------------------------------------------------------------
// Refinement Studio Types
// ------------------------------------------------------------------

export type RefinementStage =
  | 'intake'
  | 'grounding'
  | 'clarifying'
  | 'slicing'
  | 'dor_audit'
  | 'ready_to_publish'
  | 'published'

export type RefinementMode = 'idea' | 'bug' | 'security' | 'existing_issue' | 'refactor'
export type RefinementDepth = 'auto' | 'fast' | 'guided' | 'full'
export type RefinementGroundingMode = 'deterministic' | 'local' | 'frontier'
export type ADRPolicyMode = 'auto' | 'adr_pr_first' | 'inline_with_stories'
export type GateStatus = 'pass' | 'warn' | 'fail'

export interface FrontierProviderInfo {
  name: string
  default_model: string
  default_effort: string
  available: boolean
  detail: string
  capabilities: {
    supports_session_resume: boolean
    supports_json_schema: boolean
    supports_stream_events: boolean
    supports_native_skills: boolean
    supports_workspace_tools: boolean
  }
}

export interface RefinementContextPayload {
  repo_full_name: string
  default_branch: string
  base_sha: string
  local_repo_found: boolean
  detected_stack: string
  factory_yml_found: boolean
  agent_files: string[]
  overlay_skill: {
    name: string
    path: string
    source: string
    has_learned_invariants: boolean
  } | null
  grill_skill?: {
    name: string
    path: string
    source: string
  } | null
  frozen_boundaries: string[]
  standing_invariants: string[]
  sequence_counters: SequenceCounter[]
  open_pr_count: number
  pending_lessons_count: number
  default_provider: string
  default_model: string
  default_effort: string
  grounding_mode?: RefinementGroundingMode
  refinement_depth?: RefinementDepth
  require_cold_dor_audit?: boolean
  enable_legacy_dor_audit?: boolean
  frontier_tiers?: {
    fast: { model: string; effort: string }
    standard: { model: string; effort: string }
    deep: { model: string; effort: string }
  }
  adr_default_mode: 'adr_pr_first' | 'inline_with_stories'
  default_queue_label: 'status:ready' | 'status:backlog'
  providers: FrontierProviderInfo[]
}

export interface CandidateModule {
  path: string
  role: string
  pattern_notes: string
  exists_on_main: boolean
}

export interface SequenceCounter {
  name: string
  current_max: string
  next_available: string
  location: string
}

export interface OpenPRCollision {
  pr_number: number
  issue_number: number | null
  pr_title: string
  severity: 'direct' | 'soft' | 'clear'
  overlapping_paths: string[]
  recommendation: string
  pinned_dependency: boolean
}

export interface FrozenBoundaryItem {
  path: string
  source: string
  reason: string
}

export interface GroundingReport {
  base_sha: string
  detected_stack: string
  grounding_mode?: RefinementGroundingMode | null
  discovered_agent_files: string[]
  overlay_skill: string | null
  factory_yml_found: boolean
  candidate_modules: CandidateModule[]
  sequence_counters: SequenceCounter[]
  open_pr_collisions: OpenPRCollision[]
  frozen_boundaries: FrozenBoundaryItem[]
  verification_commands: Record<string, string>
  adr_assessment: {
    recommended: boolean
    reasons: string[]
    suggested_adr_path: string
  }
  summary: string
}

export interface DecisionOption {
  id: string
  label: string
  pros: string[]
  cons: string[]
  recommended: boolean
}

export interface DecisionCard {
  id: string
  title: string
  category: string
  question: string
  why_it_matters: string
  options: DecisionOption[]
  selected_option_id: string | null
  custom_answer: string
}

export interface GrillExchange {
  turn: number
  branch: string
  question: DecisionCard
  codebase_context: string
  answer_summary: string
  answered_at: string
}

export interface GrillInterviewState {
  active: boolean
  completed: boolean
  wrapped_up_early: boolean
  turn_count: number
  current_branch: string
  current_question: DecisionCard | null
  current_codebase_context: string
  resolved_branches: string[]
  remaining_branches: string[]
  exchanges: GrillExchange[]
  shared_understanding_summary: string
  skill_used: string
}

export interface RefinementPlan {
  needs_human_input: boolean
  decision_cards: DecisionCard[]
  inline_technical_decisions: string[]
  adr_proposal: {
    required: boolean
    path: string
    title: string
    markdown: string
  }
  grill?: GrillInterviewState | null
}

export interface DraftStory {
  key: string
  title: string
  layer: string
  wave: number
  parallel_lane: string
  depends_on_keys: string[]
  depends_on_issues: number[]
  reserved_sequence: string
  priority: 'P0' | 'P1' | 'P2' | 'P3'
  labels: string[]
  merge_model: string | null
  merge_effort: string | null
  estimated_scope: string
  problem_goal: string
  target_modules: string[]
  contract_spec: string
  invariants: string[]
  non_goals: string[]
  frozen_boundaries: string[]
  adversarial_edge_cases: string[]
  acceptance_criteria: string[]
  verification_commands: string[]
}

export interface DraftEpic {
  create_epic: boolean
  title: string
  summary: string
  milestone: string
  labels: string[]
  adr_reference: string
}

export interface RefinementDraft {
  epic: DraftEpic
  stories: DraftStory[]
  rationale: string
}

export interface DoRGateResult {
  gate_id: number
  status: GateStatus
  source: 'deterministic' | 'auditor' | 'hybrid'
  evidence: string
  fix_hint: string
}

export interface StoryDoRReport {
  story_key: string
  passed: boolean
  gates: DoRGateResult[]
}

export interface DoRAuditReport {
  overall_passed: boolean
  failing_gate_count: number
  warning_gate_count: number
  stories: StoryDoRReport[]
  sanitization: {
    passed: boolean
    findings: { story_key: string; pattern: string; matched_text: string }[]
  }
  summary: string
  auditor_model: string
}

export interface PublishMutationItem {
  order: number
  kind: string
  label: string
  detail: string
  story_key: string | null
}

export interface CreatedIssueRef {
  key: string
  number: number
  title: string
  html_url: string
  is_epic: boolean
}

export interface PublishResult {
  dry_run: boolean
  queue_label: string
  adr_mode: string
  mutations: PublishMutationItem[]
  epic_issue: CreatedIssueRef | null
  story_issues: CreatedIssueRef[]
  adr_pr_number: number | null
  adr_pr_url: string
  sub_issues_linked: number
  milestone_number: number | null
  labels_created: string[]
  linked_audit_id?: string | null
  linked_audit_finding_ids?: string[]
}

export interface RefinementActivity {
  stage: string
  kind: string
  label: string
  status: string
  timestamp: string
}

export interface RefinementSession {
  id: string
  repo_full_name: string
  base_branch: string
  base_sha: string
  title: string
  mode: RefinementMode
  refinement_depth?: RefinementDepth
  raw_input: string
  source_issue_number: number | null
  source_audit_id?: string | null
  source_audit_finding_ids?: string[]
  adr_policy: ADRPolicyMode
  sanitization_enabled: boolean
  grill_enabled: boolean
  stage: RefinementStage
  active_stage_running: string | null
  last_error: string | null
  provider: string
  model: string
  effort: string
  overlay_skill: string | null
  frontier_conversation_id: string
  grounding: GroundingReport | null
  refinement: RefinementPlan | null
  adr_mode_selected: 'adr_pr_first' | 'inline_with_stories'
  draft: RefinementDraft | null
  dor_report: DoRAuditReport | null
  publish_result: PublishResult | null
  activities: RefinementActivity[]
  total_usage: TokenUsage
  created_at: string
  updated_at: string
}

export interface RefinementSessionSummary {
  id: string
  title: string
  mode: RefinementMode
  refinement_depth?: RefinementDepth
  stage: RefinementStage
  active_stage_running: string | null
  repo_full_name: string
  source_issue_number: number | null
  source_audit_id?: string | null
  source_audit_finding_ids?: string[]
  provider: string
  model: string
  effort: string
  grill_enabled: boolean
  adr_policy: ADRPolicyMode
  last_error: string | null
  created_at: string
  updated_at: string
  story_count: number
  dor_passed: boolean | null
  published_issue_count: number
  total_usage: TokenUsage
}

export interface RefinementLesson {
  id: string
  repo_full_name: string
  title: string
  rule_text: string
  applies_to_globs: string[]
  adversarial_test_template: string
  evidence_run_ids: string[]
  evidence_summary: string
  occurrences: number
  status: 'pending' | 'promoted' | 'dismissed'
  promoted_target: string
  promoted_pr_url: string
  created_at: string
}

export interface CpuStats {
  usage_percent: number | null
  logical_cores: number
  physical_cores: number | null
  model_name: string | null
  frequency_mhz: number | null
  load_avg: [number, number, number] | null
  temperature_c: number | null
  temperature_sensor: string | null
  history: number[]
}

export interface MemoryStats {
  total_bytes: number | null
  used_bytes: number | null
  available_bytes: number | null
  usage_percent: number | null
  swap_total_bytes: number | null
  swap_used_bytes: number | null
  swap_percent: number | null
  history: number[]
}

export interface DiskStats {
  path: string
  total_bytes: number | null
  used_bytes: number | null
  free_bytes: number | null
  usage_percent: number | null
}

export interface GpuStats {
  id: string
  index: number
  vendor: 'nvidia' | 'amd' | string
  source: 'nvidia-smi' | 'amd-smi' | 'rocm-smi' | 'sysfs' | string
  name: string
  utilization_percent: number | null
  memory_utilization_percent: number | null
  memory_used_mb: number | null
  memory_total_mb: number | null
  vram_percent: number | null
  temperature_c: number | null
  temperature_sensor?: string | null
  temperature_edge_c?: number | null
  temperature_memory_c?: number | null
  power_draw_w: number | null
  power_limit_w: number | null
  fan_speed_percent: number | null
  clock_mhz: number | null
  history: number[]
}

export interface GpuProbes {
  nvidia_smi: boolean
  amd_smi: boolean
  rocm_smi: boolean
  amd_sysfs: boolean
}

export interface SystemStatsSnapshot {
  collected_at: string
  hostname: string
  platform: string
  uptime_seconds: number | null
  simulated: boolean
  cpu: CpuStats
  memory: MemoryStats
  disk: DiskStats
  gpus: GpuStats[]
  gpu_probes: GpuProbes
}

export interface PhaseSkillStatus {
  phase: string
  canonical_skill_name: string
  expected_path: string
  requirement: 'core' | 'conditional' | 'optional'
  required: boolean
  status: 'ok' | 'missing' | 'invalid' | 'disabled' | 'optional_missing'
  reason: string
  skill_name: string | null
  skill_path: string | null
  source: string | null
  contract_version: string | null
  char_count: number
  max_chars: number
  errors: string[]
  warnings: string[]
}

export interface RepoSkillValidationReport {
  ready: boolean
  contract_version: string
  repo_path: string
  detected_stack: string
  has_agents_md: boolean
  agents_md_path: string | null
  is_greenfield: boolean
  has_ui_surfaces: boolean
  has_security_surfaces: boolean
  merge_enabled: boolean
  phases: PhaseSkillStatus[]
  missing_required: string[]
  invalid_required: string[]
  warnings: string[]
}

export interface SkillsStatusPayload {
  repo_full_name: string
  repo_found: boolean
  local_path: string | null
  gate_mode: 'auto_onboard' | 'warn' | 'strict'
  onboard_provider: string
  onboard_model: string
  onboard_effort: string
  auto_onboard_open_pr: boolean
  available_providers: string[]
  demo_mode: boolean
  report: RepoSkillValidationReport
  summary_line: string
}

export interface OnboardingInterviewOption {
  id: string
  label: string
  description: string
  recommended: boolean
}

export interface OnboardingInterviewExchange {
  question: string
  topic: string
  why_it_matters: string
  answer: string
  selected_option_id: string | null
  options: OnboardingInterviewOption[]
}

export interface OnboardingInterviewTurn {
  done: boolean
  provider: string
  model: string
  effort: string
  summary: string
  question: string
  topic: string
  why_it_matters: string
  options: OnboardingInterviewOption[]
  recommended_option_id: string | null
  decisions_locked: string[]
  turn_number: number
  max_turns: number
}

export interface GeneratedSkillPreview {
  phase: string
  name: string
  path: string
  char_count: number
  max_chars: number
  markdown: string
}

export interface SkillsOnboardPayload {
  provider: string
  model: string
  effort: string
  used_frontier: boolean
  dry_run: boolean
  summary: string
  written_paths: string[]
  generated_agents_md: string
  generated_skills: Record<string, GeneratedSkillPreview>
  pr_url: string
  pr_number: number | null
  branch_name: string
  warnings: string[]
  status: SkillsStatusPayload
}

// ------------------------------------------------------------------
// Issue Lifecycle Diagram Types
// ------------------------------------------------------------------

export interface LifecycleFindingsCounts {
  critical: number
  major: number
  minor: number
}

export interface LifecycleStep {
  event_id: number | null
  iteration: number
  role: string
  effective_role: string
  stage: string
  tier: ExecutionTier
  model: string
  decision: string
  summary: string
  findings_counts?: LifecycleFindingsCounts
  created_at: string
  uncached_tokens: number
  estimated_cost_usd: number
  is_live: boolean
  triggered_loopback: boolean
  loopback_target: string | null
  attempt_cycle: number
}

export interface LifecycleUsage extends TokenUsage {
  total_tokens: number
  uncached_tokens: number
}

export interface LifecycleRun {
  run_id: string
  run_index: number
  is_rework: boolean
  is_live: boolean
  final_status: string
  rework_cycles: number
  branch_name: string
  pr_number: number | null
  pr_url: string
  sandbox_backend: string
  sandbox_services?: string[]
  reason: string
  started_at: string
  finished_at: string
  duration_seconds: number
  usage: LifecycleUsage
  throughput: ThroughputStats
  provenance: RunProvenance
  router_decisions?: RunRouterDecisions | null
  current_stage: string | null
  current_action: string | null
  iteration_summary?: string | null
  steps: LifecycleStep[]
}

export interface LifecycleRefinementIssueRef {
  key: string
  number: number
  title: string
  html_url: string
  is_epic: boolean
}

export interface LifecycleRefinementEvent {
  session_id: string
  mode: string
  title: string
  stage: string
  status: string
  relation: 'source' | 'created_story' | 'updated_issue' | 'superseded_source' | 'epic' | string
  provider: string
  model: string
  summary: string
  source_issue_number: number | null
  created_issues: LifecycleRefinementIssueRef[]
  updated_issue_number: number | null
  superseded_source_issue: number | null
  timestamp: string
  created_at: string
}

export interface LifecycleRescopeChild {
  number: number
  title: string
  state: string
  status_label?: string | null
}

export interface LifecycleRescopeLineage {
  split_from: number | null
  split_from_title: string | null
  superseded_by_issues: LifecycleRescopeChild[]
  is_superseded: boolean
}

export interface LifecycleTransition {
  from_type: 'refinement' | 'run'
  from_id: string
  to_type: 'run'
  to_id: string
  kind:
    | 'refined'
    | 'merge_changes_requested'
    | 'rework'
    | 'merge_gate'
    | 'retry'
    | 'escalation_retry'
    | string
  label: string
  reason: string
  tone: string
}

export interface IssueLifecyclePayload {
  target_repo: string
  issue_number: number
  issue_title: string
  issue_state: 'open' | 'closed' | 'unknown' | string
  issue_url: string
  status_label: string | null
  pr_number: number | null
  pr_url: string
  pr_state: 'open' | 'merged' | 'closed' | null
  total_runs: number
  total_rework_cycles: number
  total_duration_seconds: number
  has_live_run: boolean
  usage: LifecycleUsage
  throughput: IssueThroughput | null
  provenance: RunProvenance
  router_decisions?: RunRouterDecisions | null
  refinement_events: LifecycleRefinementEvent[]
  rescope_lineage: LifecycleRescopeLineage | null
  runs: LifecycleRun[]
  transitions: LifecycleTransition[]
}

// ------------------------------------------------------------------
// Holistic System Audit Types
// ------------------------------------------------------------------

export type SystemAuditSeverity = 'critical' | 'high' | 'medium' | 'low'

export type SystemAuditFindingStatus = 'open' | 'in_refinement' | 'pending_fix' | 'resolved'

export type SystemAuditCategory =
  | 'integration_drift'
  | 'conformance_parity'
  | 'adversarial_security'
  | 'protocol_reality'
  | 'test_hygiene'
  | 'architecture'

export type SystemAuditTrigger = 'manual' | 'periodic' | 'epic_complete'

export type SystemAuditStatus = 'running' | 'completed' | 'failed'

export interface SystemAuditFinding {
  id: string
  severity: SystemAuditSeverity
  category: SystemAuditCategory
  component: string
  title: string
  description: string
  evidence_paths: string[]
  reproduction_or_impact: string
  recommended_fix: string
  status?: SystemAuditFindingStatus
  refinement_session_id: string | null
  published_issue_numbers?: number[]
}

export interface ComponentScorecard {
  component: string
  grade: string
  strengths: string[]
  finding_ids: string[]
}

export interface AutoRemediationBatchResult {
  component: string
  finding_ids: string[]
  session_id: string
  published_issue_numbers: number[]
  status: 'published' | 'ready_to_publish' | 'skipped' | 'error'
  error: string
}

export interface AutoRemediationSummary {
  enabled: boolean
  triggered: boolean
  severities: SystemAuditSeverity[]
  queue_label: string
  priority_label: string
  max_issues_per_audit: number
  skipped_existing_session: string[]
  skipped_duplicate_open_issues: Record<string, number>
  capped_finding_ids: string[]
  batches: AutoRemediationBatchResult[]
  sessions_created: string[]
  published_issue_numbers: number[]
  errors: string[]
}

export interface SystemAuditReport {
  audit_id: string
  target_repo: string
  commit_sha: string
  merged_prs_since_last_audit: number
  trigger: SystemAuditTrigger
  overall_grade: string
  executive_summary: string
  scorecards: ComponentScorecard[]
  findings: SystemAuditFinding[]
  model: string
  provider: string
  effort?: string
  focus_components?: string[]
  skill_used?: string
  usage: TokenUsage
  created_at: string
  duration_seconds: number
  status: SystemAuditStatus
  error: string
  auto_remediation?: AutoRemediationSummary | null
}

export interface SystemAuditActivity {
  kind: string
  label: string
  detail?: string
  status: string
  timestamp: string
}

export interface SystemAuditProviderInfo {
  name: string
  default_model: string
  default_effort: string
  available: boolean
  detail: string
}

export interface SystemAuditsListPayload {
  target_repo: string
  default_branch: string
  running_audit_id: string | null
  merged_prs_since_last_audit: number
  default_provider: string
  default_model: string
  default_effort: string
  auto_trigger_every_n_merges: number
  auto_trigger_on_epic_complete: boolean
  notify_on_critical_or_high: boolean
  auto_remediate_enabled?: boolean
  auto_remediate_severities?: SystemAuditSeverity[]
  auto_remediate_max_issues_per_audit?: number
  auto_remediate_queue_label?: string
  auto_remediate_priority_label?: string
  providers: SystemAuditProviderInfo[]
  audits: SystemAuditReport[]
}

export interface SystemAuditDetailPayload {
  audit: SystemAuditReport
  activities: SystemAuditActivity[]
}

export interface SystemAuditRunResponse {
  started: boolean
  audit_id: string
  audit: SystemAuditReport
}

export interface SystemAuditSendToRefinementResponse {
  session_id: string
  session: RefinementSession
  audit: SystemAuditReport
}

export interface FrontierBenchmark {
  id: string
  label: string
  provider: string
  input_per_1m_usd: number
  cached_input_per_1m_usd: number
  output_per_1m_usd: number
}

export type DashboardTone = 'emerald' | 'amber' | 'crimson' | 'slate'

export interface VerdictSignal {
  tone: DashboardTone
  label: string
  value: string
}

export interface EffectivenessVerdict {
  tone: DashboardTone
  label: string
  headline: string
  detail: string
  signals: VerdictSignal[]
}

export interface CostComparisonMetrics {
  billing_mode?: 'cli_plan' | 'api' | 'hybrid'
  actual_total_cost_usd: number
  settled_actual_cost_usd?: number
  in_progress_frontier_equiv_cost_usd?: number
  actual_recorded_cost_usd: number
  actual_local_cost_usd: number
  actual_frontier_cost_usd: number
  estimated_unpriced_frontier_cost_usd: number
  unpriced_frontier_events: number
  frontier_token_parity_cost_usd: number
  frontier_adjusted_cost_usd: number
  gross_savings_usd: number
  gross_savings_pct: number
  net_savings_usd: number
  net_savings_pct: number
  cost_per_delivered_story_usd: number | null
  frontier_cost_per_delivered_story_usd: number | null
  wasted_cost_usd: number
  wasted_cost_pct: number
  wasted_uncached_tokens: number
  wasted_tokens_pct: number
  stalled_cost_usd?: number
  stalled_cost_pct?: number
  stalled_uncached_tokens?: number
  stalled_tokens_pct?: number
  rework_cost_usd?: number
  rework_cost_pct?: number
  rework_uncached_tokens?: number
  rework_tokens_pct?: number
}

export interface TokenTierMetrics {
  local_prompt_tokens: number
  local_cached_tokens: number
  local_completion_tokens: number
  local_uncached_tokens: number
  frontier_prompt_tokens: number
  frontier_cached_tokens: number
  frontier_completion_tokens: number
  frontier_uncached_tokens: number
  local_share_pct: number
  frontier_share_pct: number
  local_cache_hit_pct: number
  frontier_cache_hit_pct: number
  local_calls: number
  frontier_calls: number
  deterministic_calls: number
}

export interface AttemptBucket {
  bucket: string
  stories: number
  delivered: number
  stalled: number
}

export interface EffectivenessMetrics {
  total_stories: number
  delivered_stories: number
  awaiting_merge_stories: number
  in_progress_stories: number
  needs_human_stories: number
  blocked_stories: number
  total_runs: number
  total_sub_tasks_rolled_up: number
  stories_split_count: number
  story_delivery_rate_pct: number
  first_pass_story_rate_pct: number
  autonomous_local_story_rate_pct: number
  local_only_story_rate_pct: number
  needs_human_rate_pct: number
  fallback_unblock_story_rate_pct: number
  rescope_story_rate_pct: number
  merge_first_pass_rate_pct: number
  effort_basis: 'delivered' | 'all'
  avg_attempts_per_story: number
  median_attempts_per_story: number
  max_attempts_per_story: number
  avg_turns_per_story: number
  median_turns_per_story: number
  max_turns_per_story: number
  avg_local_turns_per_story: number
  avg_frontier_turns_per_story: number
  avg_rework_rounds_per_story: number
  avg_merge_rounds_per_story: number
  avg_sub_tasks_per_story: number
  avg_duration_seconds_per_story: number
  median_duration_seconds_per_story: number
  avg_tokens_per_second: number
  max_tokens_per_second: number
  attempt_distribution: AttemptBucket[]
}

export interface StageFrictionEntry {
  stage: string
  label: string
  tier_primary: 'local' | 'frontier' | 'mixed' | 'deterministic'
  total_calls: number
  pass_calls: number
  fail_calls: number
  fail_rate_pct: number
  uncached_tokens: number
  actual_cost_usd: number
  frontier_parity_cost_usd: number
}

export interface RoleBreakdownEntry {
  role: string
  label: string
  tier: 'local' | 'frontier' | 'deterministic'
  calls: number
  fail_calls: number
  prompt_tokens: number
  cached_tokens: number
  completion_tokens: number
  uncached_tokens: number
  actual_cost_usd: number
  frontier_parity_cost_usd: number
}

export interface TimelinePoint {
  date: string
  runs: number
  merged_runs: number
  rework_runs: number
  failed_runs: number
  actual_cost_usd: number
  frontier_adjusted_cost_usd: number
  frontier_parity_cost_usd: number
  cumulative_actual_cost_usd: number
  cumulative_frontier_adjusted_cost_usd: number
  local_uncached_tokens: number
  frontier_uncached_tokens: number
}

export interface StorySubTaskRow {
  issue_number: number
  title: string
  latest_status: string
  run_attempts: number
  rework_rounds: number
  merge_rounds: number
  llm_turns: number
  local_turns: number
  frontier_turns: number
  duration_seconds: number
  actual_cost_usd: number
  latest_run_id: string
}

export type StoryOutcome = 'delivered' | 'awaiting_merge' | 'in_progress' | 'needs_human' | 'blocked'

export interface UserStoryRow {
  story_number: number
  target_repo: string
  title: string
  outcome: StoryOutcome
  latest_status: string
  first_pass: boolean
  sub_task_count: number
  sub_tasks: StorySubTaskRow[]
  run_attempts: number
  rework_rounds: number
  merge_rounds: number
  llm_turns: number
  local_turns: number
  frontier_turns: number
  fallback_unblocks: number
  block_resolutions?: number
  rescopes: number
  duration_seconds: number
  local_uncached_tokens: number
  frontier_uncached_tokens: number
  local_share_pct: number
  actual_cost_usd: number
  frontier_parity_cost_usd: number
  frontier_adjusted_cost_usd: number
  net_savings_usd: number
  provenance_badge: string
  latest_run_id: string
  last_activity_at: string
  pr_number: number | null
  pr_url: string
}

export interface RepoSummaryRow {
  target_repo: string
  stories: number
  delivered_stories: number
  delivery_rate_pct: number
  avg_attempts_per_story: number
  avg_turns_per_story: number
  actual_cost_usd: number
  frontier_adjusted_cost_usd: number
  net_savings_usd: number
  local_share_pct: number
}

export interface DashboardPayload {
  generated_at: string
  scope: 'repo' | 'all'
  target_repo: string
  days: number
  benchmark: FrontierBenchmark
  available_benchmarks: FrontierBenchmark[]
  frontier_efficiency: number
  verdict: EffectivenessVerdict
  cost_comparison: CostComparisonMetrics
  tokens: TokenTierMetrics
  effectiveness: EffectivenessMetrics
  stage_friction: StageFrictionEntry[]
  role_breakdown: RoleBreakdownEntry[]
  timeline: TimelinePoint[]
  stories: UserStoryRow[]
  repos: RepoSummaryRow[]
}


