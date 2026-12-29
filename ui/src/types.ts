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
  acceptance_criteria_count: number
  uat_overrides?: IssueUATOverrides | null
  html_url: string
  existing_pr: PullRequestBrief | null
  reason: string
  latest_run: RunBrief | null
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
  }
  fetched_at?: string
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

export interface QaCommandProgress {
  name: string
  command: string
  status: 'running' | 'passed' | 'failed'
  exit_code: number | null
  duration_seconds: number | null
}

export interface ReviewRoutingLive {
  reviewers: string[]
  protected_paths_hit: string[]
  reasons: Record<string, string>
}

export interface LiveActivityItem {
  kind: 'prep' | 'llm' | 'tool' | 'check' | 'qa' | 'routing' | 'repair' | 'stage' | 'rework'
  role: string
  label: string
  detail?: string
  status: 'running' | 'ok' | 'warn' | 'error'
  elapsed_seconds?: number
  tokens?: number
  timestamp: string
}

export interface ActiveRunState {
  run_id: string
  issue_number: number
  issue_title: string
  branch_name: string
  is_rework: boolean
  profile: string
  current_stage: string
  current_phase?: string
  current_action?: string
  current_step?: number
  max_steps?: number
  active_model?: string
  rework_cycles: number
  dev_retry_cycles?: number
  stagnant_cycles?: number
  max_rework_cycles: number
  max_stagnant_cycles?: number
  max_wall_time_seconds?: number
  max_tokens: number
  max_cost_usd: number
  usage: TokenUsage
  started_at: string
  stage_started_at?: string
  action_started_at?: string
  last_activity_at?: string
  dev_commands?: QaCommandProgress[]
  qa_commands?: QaCommandProgress[]
  review_routing?: ReviewRoutingLive | null
  activities?: LiveActivityItem[]
  stages: ActiveStageRecord[]
  rework_events: {
    rework_cycles: number
    dev_retry_cycles?: number
    is_dev_retry?: boolean
    stagnant_cycles?: number
    made_progress?: boolean
    rejecting_gate: string
    feedback: string
    timestamp: string
  }[]
}

export interface DaemonState {
  running: boolean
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
  reason: string
  started_at: string
  finished_at: string
  has_diff?: boolean
}

export interface RuntimeState {
  worker_state: 'idle' | 'running'
  active_run: ActiveRunState | null
  last_run: RunSummary | null
  last_error: string | null
  daemon: DaemonState
  recent_logs: LogEntry[]
  unread_notifications?: number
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
  external_uat?: ExternalUATOverview
  roles: Record<string, { model: string; max_tool_steps: number; max_tokens: number }>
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
  model: string
  iteration: number
  decision: string
  prompt_tokens: number
  cached_tokens: number
  completion_tokens: number
  total_tokens: number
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
  has_diff: boolean
  events: RoleEventSummary[]
}

export type StreamEvent = {
  type: string
  timestamp?: string
  [key: string]: unknown
}
