import {
  Activity,
  AlertTriangle,
  ArrowRight,
  BookOpen,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Code2,
  ExternalLink,
  GitBranch,
  Layers,
  Loader2,
  Lock,
  MessageSquare,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Send,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Trash2,
  Wand2,
  X,
  Zap,
} from 'lucide-react'
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api } from '../api'
import { formatRelativeTime } from '../format'
import type {
  ADRPolicyMode,
  DraftStory,
  RefinementActivity,
  RefinementContextPayload,
  RefinementDepth,
  RefinementLesson,
  RefinementMode,
  RefinementSession,
  RefinementSessionSummary,
  PublishResult,
} from '../types'
import { EdgeDock, type EdgeDockTab } from './EdgeDock'
import { HumanText } from './HumanText'

type RefineDockTab = 'drafts' | 'activity'

interface RefinementStudioViewProps {
  activeRepo: string
  demoMode: boolean
  initialIssueNumber?: number | null
  onClearInitialIssue?: () => void
  initialSessionId?: string | null
  onClearInitialSession?: () => void
  onSelectSession?: (sessionId: string | null, opts?: { replace?: boolean }) => void
  onNavigateBoard: () => void
  onRunIssue?: (issueNumber: number, forceRework?: boolean) => void
  liveSessionsById?: Record<string, RefinementSessionSummary>
  liveActivitiesById?: Record<string, RefinementActivity[]>
  liveStageStartedAtById?: Record<string, number>
  onSessionDeleted?: (sessionId: string) => void
  reconnectEpoch?: number
}

interface PendingStageState {
  token: number
  step: number
  stageKey: string
  label: string
  startedAt: number
}

interface SessionNotice {
  kind: 'info' | 'error'
  message: string
}

const STAGES: { id: number; key: string; label: string; subtitle: string }[] = [
  { id: 1, key: 'describe', label: '1. Describe', subtitle: 'Quick Draft or Grill Me' },
  { id: 2, key: 'review', label: '2. Review Draft', subtitle: 'Stories, DAG & checks' },
  { id: 3, key: 'publish', label: '3. Publish', subtitle: 'Queue on GitHub' },
]

const INTAKE_MODES: { value: RefinementMode; label: string }[] = [
  { value: 'idea', label: 'New Feature' },
  { value: 'bug', label: 'Bug Report' },
  { value: 'security', label: 'Security Finding' },
  { value: 'refactor', label: 'Refactor' },
]

function stageToStepNumber(stage: RefinementSession['stage']): number {
  switch (stage) {
    case 'intake':
    case 'grounding':
    case 'clarifying':
      return 1
    case 'slicing':
    case 'dor_audit':
    case 'ready_to_publish':
      return 2
    case 'published':
      return 3
  }
}

function runningStageToStepNumber(activeStageRunning: string | null | undefined): number | null {
  if (!activeStageRunning) return null
  if (activeStageRunning === 'grounding' || activeStageRunning === 'clarifying') return 1
  if (
    activeStageRunning === 'slicing' ||
    activeStageRunning === 'fast_refine' ||
    activeStageRunning === 'dor_audit' ||
    activeStageRunning === 'auto_fix_dor' ||
    activeStageRunning.startsWith('refine:')
  ) {
    return 2
  }
  if (activeStageRunning === 'publish' || activeStageRunning === 'publishing') return 3
  return null
}

function parseRunningStageStartMs(session: RefinementSession | null): number | null {
  if (!session?.active_stage_running) return null
  const targetStage = session.active_stage_running
  for (let i = session.activities.length - 1; i >= 0; i -= 1) {
    const act = session.activities[i]
    if (act.kind === 'stage' && act.status === 'running' && act.stage === targetStage) {
      const parsed = Date.parse(act.timestamp)
      if (Number.isFinite(parsed)) return parsed
    }
  }
  const fallback = Date.parse(session.updated_at)
  return Number.isFinite(fallback) ? fallback : null
}

function toSessionSummary(sess: RefinementSession): RefinementSessionSummary {
  const pub = sess.publish_result
  const publishedCount = pub
    ? pub.story_issues.length + (pub.epic_issue ? 1 : 0)
    : 0
  return {
    id: sess.id,
    title: sess.title,
    mode: sess.mode,
    refinement_depth: sess.refinement_depth ?? 'fast',
    stage: sess.stage,
    active_stage_running: sess.active_stage_running,
    repo_full_name: sess.repo_full_name,
    source_issue_number: sess.source_issue_number,
    source_audit_id: sess.source_audit_id ?? null,
    source_audit_finding_ids: sess.source_audit_finding_ids ?? [],
    provider: sess.provider,
    model: sess.model,
    effort: sess.effort,
    grill_enabled: Boolean(sess.grill_enabled),
    adr_policy: sess.adr_policy,
    last_error: sess.last_error,
    created_at: sess.created_at,
    updated_at: sess.updated_at,
    story_count: sess.draft?.stories.length ?? 0,
    dor_passed: sess.dor_report ? Boolean(sess.dor_report.overall_passed) : null,
    published_issue_count: publishedCount,
    total_usage: sess.total_usage,
  }
}

function mergeSessionUpdates(
  prev: RefinementSessionSummary[],
  changed: RefinementSessionSummary[],
): RefinementSessionSummary[] {
  const byId = new Map<string, RefinementSessionSummary>()
  for (const updated of changed) {
    byId.set(updated.id, updated)
  }
  const seen = new Set<string>()
  const updatedExisting = prev.map((item) => {
    const replacement = byId.get(item.id)
    if (!replacement) return item
    seen.add(item.id)
    return replacement
  })
  const added = changed.filter((item) => !seen.has(item.id))
  return added.length > 0 ? [...added, ...updatedExisting] : updatedExisting
}

function runningStageDefaultLabel(activeStageRunning: string): string {
  switch (activeStageRunning) {
    case 'grounding':
      return 'Inspecting live repository context (0 Frontier tokens)...'
    case 'clarifying':
      return 'Preparing Grill Me spec question...'
    case 'slicing':
      return 'Drafting concise human Stories & dependency DAG...'
    case 'fast_refine':
      return 'Drafting stories (repo scan → AI draft → checks)...'
    case 'dor_audit':
      return 'Running readiness audit...'
    case 'auto_fix_dor':
      return 'Applying readiness fixes...'
    case 'publish':
    case 'publishing':
      return 'Publishing Stories to GitHub...'
    default:
      if (activeStageRunning.startsWith('refine:')) {
        return `Updating ${activeStageRunning.slice('refine:'.length)}...`
      }
      return `Running ${activeStageRunning}...`
  }
}

const STAGE_PROGRESS_COPY: Record<
  number,
  { title: string; subtitle: string; backLabel: string }
> = {
  1: {
    title: 'Guided Spec · Clarifying Questions',
    subtitle:
      'Scanning the repository (0 Frontier tokens) and preparing the next high-leverage product or architecture decision.',
    backLabel: '← Back to Describe',
  },
  2: {
    title: 'Drafting Stories & Dependencies',
    subtitle:
      'Grounding against the live repository and drafting concise, end-to-end stories with automated structural checks.',
    backLabel: '← Back to Describe',
  },
  3: {
    title: 'Publishing to GitHub',
    subtitle:
      'Creating Stories (and optional Epic / ADR) in topological order with resolved depends_on links.',
    backLabel: '← Back to Review Draft',
  },
}

function renderStoryPreviewMarkdown(story: DraftStory, epicTitle: string): string {
  const deps = [
    ...story.depends_on_keys.map((k) => `#<${k}>`),
    ...story.depends_on_issues.map((n) => `#${n}`),
  ]
  const depText = deps.length > 0 ? deps.join(', ') : 'None'
  const metaLines = ['<!-- factory-meta', `depends_on: [${deps.join(', ')}]`]
  if (story.merge_model || story.merge_effort) {
    metaLines.push('merge:')
    if (story.merge_model) metaLines.push(`  model: ${story.merge_model}`)
    if (story.merge_effort) metaLines.push(`  effort: ${story.merge_effort}`)
  }
  metaLines.push('-->')

  return [
    ...metaLines,
    '',
    `Parent Epic: #<epic> (${epicTitle || 'Epic'})  Depends on: ${depText}`,
    '',
    '## Problem / Goal',
    story.problem_goal || story.title,
    '',
    '## Architecture & Technical Specification',
    `- **Target Modules:** ${story.target_modules.map((m) => `\`${m}\``).join(', ') || '(none)'}`,
    story.reserved_sequence ? `- **Reserved Sequence:** \`${story.reserved_sequence}\`` : '',
    `- **Schema / API / Wire Contract:** ${story.contract_spec || '(none)'}`,
    '- **Concurrency, State & Security Invariants:**',
    ...story.invariants.map((inv) => `  - ${inv}`),
    '',
    '## Non-Goals & Frozen Boundaries',
    ...story.non_goals.map((ng) => `- **Out of Scope:** ${ng}`),
    `- **Frozen Boundaries (DO NOT MODIFY):** ${story.frozen_boundaries.map((f) => `\`${f}\``).join(', ') || '(none)'}`,
    '',
    '## Adversarial Edge Cases to Cover',
    ...story.adversarial_edge_cases.map((c) => `- ${c}`),
    '',
    '## Acceptance Criteria',
    ...story.acceptance_criteria.map((ac) => `- [ ] ${ac}`),
  ]
    .filter((line) => line !== undefined)
    .join('\n')
}

export const RefinementStudioView = memo(function RefinementStudioView({
  activeRepo,
  demoMode,
  initialIssueNumber,
  onClearInitialIssue,
  initialSessionId,
  onClearInitialSession,
  onSelectSession,
  onNavigateBoard,
  onRunIssue,
  liveSessionsById,
  liveActivitiesById,
  liveStageStartedAtById,
  onSessionDeleted,
  reconnectEpoch = 0,
}: RefinementStudioViewProps) {
  const [context, setContext] = useState<RefinementContextPayload | null>(null)
  const [sessions, setSessions] = useState<RefinementSessionSummary[]>([])
  const [activeSession, setActiveSession] = useState<RefinementSession | null>(null)
  const [activeStep, setActiveStep] = useState<number>(1)
  const [loading, setLoading] = useState<boolean>(true)
  const [pendingStagesBySession, setPendingStagesBySession] = useState<
    Record<string, PendingStageState>
  >({})
  const [creatingDraft, setCreatingDraft] = useState<{ token: number; startedAt: number } | null>(
    null,
  )
  const [sessionNotices, setSessionNotices] = useState<Record<string, SessionNotice>>({})
  const [dismissedServerErrors, setDismissedServerErrors] = useState<Record<string, string>>({})
  const [draftErrorMsg, setDraftErrorMsg] = useState<string | null>(null)
  const [globalBusyLabel, setGlobalBusyLabel] = useState<string | null>(null)
  const [globalNotice, setGlobalNotice] = useState<SessionNotice | null>(null)

  // Intake composer state (used for brand-new session or editing Stage 1)
  const [intakeTitle, setIntakeTitle] = useState<string>('')
  const [intakeBody, setIntakeBody] = useState<string>('')
  const [intakeMode, setIntakeMode] = useState<RefinementMode>('idea')
  const [refinementDepth, setRefinementDepth] = useState<RefinementDepth>('fast')
  const [intakeIssueNum, setIntakeIssueNum] = useState<string>('')
  const [adrPolicy, setAdrPolicy] = useState<ADRPolicyMode>('auto')
  const [sanitizationEnabled, setSanitizationEnabled] = useState<boolean>(false)
  const [grillEnabled, setGrillEnabled] = useState<boolean>(false)
  const [provider, setProvider] = useState<string>('antigravity')
  const [model, setModel] = useState<string>('gemini-4-neon')
  const [effort, setEffort] = useState<string>('high')

  // Advanced disclosure (collapsed by default) & right-edge EdgeDock
  const [advancedOpen, setAdvancedOpen] = useState<boolean>(false)
  const [showGroundingJson, setShowGroundingJson] = useState<boolean>(false)
  const [activeDock, setActiveDock] = useState<RefineDockTab | null>(null)
  const toggleDock = useCallback((tab: RefineDockTab) => {
    setActiveDock((prev) => (prev === tab ? null : tab))
  }, [])

  // Guided Spec (Grill Me / Decision Cards) state
  const [decisionSelections, setDecisionSelections] = useState<Record<string, string>>({})
  const [customAnswers, setCustomAnswers] = useState<Record<string, string>>({})
  const [grillSelectedOption, setGrillSelectedOption] = useState<string>('')
  const [grillCustomAnswer, setGrillCustomAnswer] = useState<string>('')
  const [grillFollowUpTopic, setGrillFollowUpTopic] = useState<string>('')
  const [adrMode, setAdrMode] = useState<'adr_pr_first' | 'inline_with_stories'>('adr_pr_first')
  const [adrMarkdown, setAdrMarkdown] = useState<string>('')

  // Step 2 Review Draft state (including inline edit)
  const [selectedStoryKey, setSelectedStoryKey] = useState<string>('')
  const [storyViewMode, setStoryViewMode] = useState<'structured' | 'markdown'>('structured')
  const [customRefinePrompt, setCustomRefinePrompt] = useState<string>('')
  const [newEdgeCaseText, setNewEdgeCaseText] = useState<string>('')
  const [editingStoryKey, setEditingStoryKey] = useState<string | null>(null)
  const [editStoryTitle, setEditStoryTitle] = useState<string>('')
  const [editStoryGoal, setEditStoryGoal] = useState<string>('')
  const [editStoryContract, setEditStoryContract] = useState<string>('')
  const [editStoryAcs, setEditStoryAcs] = useState<string>('')

  // Step 3 Publish state (scoped to session_id so plans never bleed across sessions)
  const [queueLabel, setQueueLabel] = useState<'status:ready' | 'status:backlog'>('status:ready')
  const [dryRunState, setDryRunState] = useState<{
    sessionId: string
    plan: PublishResult
  } | null>(null)
  const dryRunPlan =
    activeSession && dryRunState?.sessionId === activeSession.id ? dryRunState.plan : null

  // Legacy Lessons modal & Overlay scaffold preview (tucked under Advanced)
  const [lessonsOpen, setLessonsOpen] = useState<boolean>(false)
  const [lessons, setLessons] = useState<RefinementLesson[]>([])
  const [lessonFilter, setLessonFilter] = useState<'all' | 'pending' | 'promoted' | 'dismissed'>('all')
  const [harvestingLessons, setHarvestingLessons] = useState<boolean>(false)
  const [lessonActionId, setLessonActionId] = useState<string | null>(null)
  const [lessonNotice, setLessonNotice] = useState<string | null>(null)
  const [lessonError, setLessonError] = useState<string | null>(null)
  const [scaffoldPreview, setScaffoldPreview] = useState<{
    path: string
    content: string
    pr_url: string
  } | null>(null)

  useEffect(() => {
    if (!lessonsOpen && !scaffoldPreview) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      if (scaffoldPreview) {
        setScaffoldPreview(null)
      } else if (lessonsOpen) {
        setLessonsOpen(false)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [lessonsOpen, scaffoldPreview])

  const onClearInitialIssueRef = useRef(onClearInitialIssue)
  useEffect(() => {
    onClearInitialIssueRef.current = onClearInitialIssue
  }, [onClearInitialIssue])

  const initialIssueRef = useRef<number | null>(initialIssueNumber ?? null)
  useEffect(() => {
    initialIssueRef.current = initialIssueNumber ?? null
  }, [initialIssueNumber])

  const initialSessionIdRef = useRef<string | null>(initialSessionId ?? null)
  useEffect(() => {
    initialSessionIdRef.current = initialSessionId ?? null
  }, [initialSessionId])

  const onClearInitialSessionRef = useRef(onClearInitialSession)
  useEffect(() => {
    onClearInitialSessionRef.current = onClearInitialSession
  }, [onClearInitialSession])

  const activeRepoRef = useRef<string>(activeRepo)
  useEffect(() => {
    activeRepoRef.current = activeRepo
  }, [activeRepo])

  const activeSessionIdRef = useRef<string | null>(null)
  useEffect(() => {
    activeSessionIdRef.current = activeSession?.id ?? null
  }, [activeSession?.id])

  const activeStepRef = useRef<number>(activeStep)
  useEffect(() => {
    activeStepRef.current = activeStep
  }, [activeStep])

  const stageTokenRef = useRef<number>(0)
  const draftTokenRef = useRef<number>(0)

  const liveSessionsByIdRef = useRef<Record<string, RefinementSessionSummary> | undefined>(
    liveSessionsById,
  )
  useEffect(() => {
    liveSessionsByIdRef.current = liveSessionsById
  }, [liveSessionsById])

  const appliedLiveSessionsRef = useRef<Map<string, RefinementSessionSummary>>(new Map())
  const fullSessionsCacheRef = useRef<Map<string, RefinementSession>>(new Map())
  const detailRequestIdRef = useRef<number>(0)

  const beginPendingStage = useCallback(
    (
      sessionId: string,
      step: number,
      stageKey: string,
      label: string,
      startedAt = Date.now(),
    ): number => {
      const token = ++stageTokenRef.current
      setPendingStagesBySession((prev) => ({
        ...prev,
        [sessionId]: { token, step, stageKey, label, startedAt },
      }))
      return token
    },
    [],
  )

  const endPendingStage = useCallback((sessionId: string, token: number) => {
    setPendingStagesBySession((prev) => {
      if (prev[sessionId]?.token !== token) return prev
      const next = { ...prev }
      delete next[sessionId]
      return next
    })
  }, [])

  const setSessionNotice = useCallback((sessionId: string, notice: SessionNotice) => {
    setSessionNotices((prev) => ({ ...prev, [sessionId]: notice }))
  }, [])

  const clearSessionNotice = useCallback((sessionId: string) => {
    setSessionNotices((prev) => {
      if (!(sessionId in prev)) return prev
      const next = { ...prev }
      delete next[sessionId]
      return next
    })
  }, [])

  const syncFromSession = useCallback(
    (sess: RefinementSession, opts?: { preserveFormEdits?: boolean }) => {
      const isSameSession = activeSessionIdRef.current === sess.id
      activeSessionIdRef.current = sess.id
      fullSessionsCacheRef.current.set(sess.id, sess)
      setActiveSession(sess)

      if (opts?.preserveFormEdits && isSameSession) {
        return
      }

      setIntakeTitle(sess.title)
      setIntakeBody(sess.raw_input)
      setIntakeMode(sess.mode)
      setRefinementDepth(sess.refinement_depth ?? 'fast')
      setIntakeIssueNum(sess.source_issue_number ? String(sess.source_issue_number) : '')
      setAdrPolicy(sess.adr_policy)
      setSanitizationEnabled(sess.sanitization_enabled)
      setGrillEnabled(Boolean(sess.grill_enabled))
      setProvider(sess.provider)
      setModel(sess.model)
      setEffort(sess.effort)
      setAdrMode(sess.adr_mode_selected)

      if (!isSameSession) {
        setGrillFollowUpTopic('')
        setCustomRefinePrompt('')
        setNewEdgeCaseText('')
        setEditingStoryKey(null)
      }

      if (sess.refinement) {
        const sel: Record<string, string> = {}
        const cust: Record<string, string> = {}
        for (const card of sess.refinement.decision_cards) {
          if (card.selected_option_id) sel[card.id] = card.selected_option_id
          else if (card.options.length > 0) {
            const rec = card.options.find((o) => o.recommended) ?? card.options[0]
            sel[card.id] = rec.id
          }
          if (card.custom_answer) cust[card.id] = card.custom_answer
        }
        setDecisionSelections(sel)
        setCustomAnswers(cust)
        setAdrMarkdown(sess.refinement.adr_proposal.markdown || '')

        const activeQ = sess.refinement.grill?.current_question
        if (activeQ) {
          const defaultOpt =
            activeQ.selected_option_id ??
            (activeQ.options.find((o) => o.recommended) ?? activeQ.options[0])?.id ??
            ''
          setGrillSelectedOption(defaultOpt)
          setGrillCustomAnswer(activeQ.custom_answer || '')
        } else {
          setGrillSelectedOption('')
          setGrillCustomAnswer('')
        }
      } else {
        setDecisionSelections({})
        setCustomAnswers({})
        setAdrMarkdown('')
        setGrillSelectedOption('')
        setGrillCustomAnswer('')
      }

      if (sess.draft && sess.draft.stories.length > 0) {
        setSelectedStoryKey((prev) =>
          isSameSession && sess.draft?.stories.some((s) => s.key === prev)
            ? prev
            : sess.draft!.stories[0].key,
        )
      } else {
        setSelectedStoryKey('')
        setEditingStoryKey(null)
      }
    },
    [],
  )

  const selectSessionById = useCallback(
    async (
      sessionId: string,
      opts?: {
        summary?: RefinementSessionSummary
        targetStep?: number
        preserveFormEdits?: boolean
        forceFetch?: boolean
      },
    ): Promise<RefinementSession | null> => {
      activeSessionIdRef.current = sessionId
      if (opts?.targetStep !== undefined) {
        setActiveStep(opts.targetStep)
      }

      const cached = fullSessionsCacheRef.current.get(sessionId)
      const summary = opts?.summary
      const cacheFresh =
        Boolean(cached) &&
        !opts?.forceFetch &&
        (!summary ||
          (cached!.updated_at === summary.updated_at &&
            cached!.stage === summary.stage &&
            cached!.active_stage_running === summary.active_stage_running &&
            cached!.last_error === summary.last_error))

      if (cached && cacheFresh) {
        syncFromSession(cached, { preserveFormEdits: opts?.preserveFormEdits })
        return cached
      }

      const reqId = ++detailRequestIdRef.current
      try {
        const full = await api.getRefinementSession(sessionId)
        fullSessionsCacheRef.current.set(full.id, full)
        setSessions((prev) => mergeSessionUpdates(prev, [toSessionSummary(full)]))
        if (detailRequestIdRef.current !== reqId || activeSessionIdRef.current !== sessionId) {
          return full
        }
        syncFromSession(full, { preserveFormEdits: opts?.preserveFormEdits })
        const missingStepData =
          (activeStepRef.current === 2 || activeStepRef.current === 3) && !full.draft
        if (
          opts?.targetStep === undefined &&
          !full.active_stage_running &&
          full.last_error &&
          missingStepData
        ) {
          setActiveStep(stageToStepNumber(full.stage))
        }
        return full
      } catch (err) {
        if (detailRequestIdRef.current === reqId) {
          setGlobalNotice({
            kind: 'error',
            message: err instanceof Error ? err.message : 'Failed to load intake session',
          })
        }
        return null
      }
    },
    [syncFromSession],
  )

  // Load repo context, sessions, and lessons only on mount or when activeRepo changes
  useEffect(() => {
    let canceled = false
    const launchedWithIssue = initialIssueRef.current != null

    const loadRepoContext = async () => {
      setLoading(true)
      setGlobalNotice(null)
      setPendingStagesBySession({})
      setCreatingDraft(null)
      setSessionNotices({})
      setDismissedServerErrors({})
      setDraftErrorMsg(null)
      setDryRunState(null)
      appliedLiveSessionsRef.current = new Map()
      fullSessionsCacheRef.current = new Map()
      detailRequestIdRef.current += 1
      try {
        const [ctx, sessRes, lesRes] = await Promise.all([
          api.getRefinementContext(),
          api.listRefinementSessions(50),
          api.listRefinementLessons(),
        ])
        if (canceled) return

        // Merge any fresher SSE snapshots cached in App while tab was unmounted
        const cachedLive = liveSessionsByIdRef.current ?? {}
        const mergedById = new Map<string, RefinementSessionSummary>()
        for (const sess of sessRes.sessions) {
          mergedById.set(sess.id, sess)
        }
        for (const liveSess of Object.values(cachedLive)) {
          appliedLiveSessionsRef.current.set(liveSess.id, liveSess)
          if (liveSess.repo_full_name && liveSess.repo_full_name !== activeRepo) {
            continue
          }
          const existing = mergedById.get(liveSess.id)
          if (
            !existing ||
            liveSess.updated_at > existing.updated_at ||
            (liveSess.updated_at === existing.updated_at &&
              Boolean(liveSess.active_stage_running) &&
              !existing.active_stage_running)
          ) {
            mergedById.set(liveSess.id, liveSess)
          }
        }
        const mergedSessions = Array.from(mergedById.values()).sort((a, b) =>
          b.updated_at.localeCompare(a.updated_at),
        )

        setContext(ctx)
        setSessions(mergedSessions)
        setLessons(lesRes.lessons)
        setProvider(ctx.default_provider)
        setModel(ctx.default_model)
        setEffort(ctx.default_effort)
        setAdrMode(ctx.adr_default_mode)
        setQueueLabel(ctx.default_queue_label)

        if (launchedWithIssue) {
          return
        }

        if (mergedSessions.length > 0) {
          const requestedId = initialSessionIdRef.current
          const target =
            (requestedId && mergedSessions.find((s) => s.id === requestedId)) || mergedSessions[0]
          const targetStep =
            runningStageToStepNumber(target.active_stage_running) ?? stageToStepNumber(target.stage)
          await selectSessionById(target.id, {
            summary: target,
            targetStep,
            forceFetch: true,
          })
          if (canceled) return
          if (requestedId && target.id === requestedId) {
            onClearInitialSessionRef.current?.()
          }
        } else {
          activeSessionIdRef.current = null
          setActiveSession(null)
          setActiveStep(1)
        }
      } catch (err) {
        if (!canceled) {
          setGlobalNotice({
            kind: 'error',
            message: err instanceof Error ? err.message : 'Failed to load Backlog Intake context',
          })
        }
      } finally {
        if (!canceled) {
          setLoading(false)
        }
      }
    }

    void loadRepoContext()
    return () => {
      canceled = true
    }
  }, [activeRepo, selectSessionById])

  const prevRouteSessionIdRef = useRef<string | null>(initialSessionId ?? null)
  const sessionsRef = useRef<RefinementSessionSummary[]>(sessions)
  useEffect(() => {
    sessionsRef.current = sessions
  }, [sessions])

  // Select a specific session when handed off from System Audit View or browser Back/Forward
  useEffect(() => {
    const prevRouteSessionId = prevRouteSessionIdRef.current
    const nextRouteSessionId = initialSessionId ?? null
    prevRouteSessionIdRef.current = nextRouteSessionId

    if (!nextRouteSessionId) {
      if (
        prevRouteSessionId !== null &&
        activeSessionIdRef.current !== null &&
        sessionsRef.current.length > 0
      ) {
        const fallback = sessionsRef.current[0]
        if (fallback && fallback.id !== activeSessionIdRef.current) {
          const fallbackStep =
            runningStageToStepNumber(fallback.active_stage_running) ??
            stageToStepNumber(fallback.stage)
          void selectSessionById(fallback.id, {
            summary: fallback,
            targetStep: fallbackStep,
          })
        }
      }
      return
    }

    if (activeSessionIdRef.current === nextRouteSessionId) {
      onClearInitialSessionRef.current?.()
      return
    }

    let canceled = false
    const match = sessionsRef.current.find((s) => s.id === nextRouteSessionId)
    const targetStep = match
      ? (runningStageToStepNumber(match.active_stage_running) ?? stageToStepNumber(match.stage))
      : undefined
    void selectSessionById(nextRouteSessionId, {
      summary: match,
      targetStep,
      forceFetch: !match,
    }).then((full) => {
      if (canceled || !full) return
      if (targetStep === undefined) {
        setActiveStep(
          runningStageToStepNumber(full.active_stage_running) ?? stageToStepNumber(full.stage),
        )
      }
      onClearInitialSessionRef.current?.()
    })
    return () => {
      canceled = true
    }
  }, [initialSessionId, selectSessionById])

  // Pre-populate Step 1 intake when launched from an existing issue
  useEffect(() => {
    if (!initialIssueNumber) return
    draftTokenRef.current += 1
    detailRequestIdRef.current += 1
    activeSessionIdRef.current = null
    setActiveSession(null)
    setIntakeMode('existing_issue')
    setRefinementDepth('fast')
    setGrillEnabled(false)
    setIntakeIssueNum(String(initialIssueNumber))
    setIntakeTitle(`Issue #${initialIssueNumber}`)
    setIntakeBody('')
    setDecisionSelections({})
    setCustomAnswers({})
    setAdrMarkdown('')
    setGrillSelectedOption('')
    setGrillCustomAnswer('')
    setGrillFollowUpTopic('')
    setSelectedStoryKey('')
    setEditingStoryKey(null)
    setCustomRefinePrompt('')
    setNewEdgeCaseText('')
    setDraftErrorMsg(null)
    setAdvancedOpen(true)
    setActiveStep(1)
    onClearInitialIssueRef.current?.()
  }, [initialIssueNumber])

  // Apply live SSE session updates for EVERY changed session without cross-session hijacking
  useEffect(() => {
    if (!liveSessionsById) return
    const changed: RefinementSessionSummary[] = []
    for (const sess of Object.values(liveSessionsById)) {
      if (appliedLiveSessionsRef.current.get(sess.id) === sess) continue
      appliedLiveSessionsRef.current.set(sess.id, sess)
      if (sess.repo_full_name && sess.repo_full_name !== activeRepoRef.current) {
        continue
      }
      changed.push(sess)
    }
    if (changed.length === 0) return

    setSessions((prev) => mergeSessionUpdates(prev, changed))

    for (const updated of changed) {
      if (activeSessionIdRef.current && updated.id === activeSessionIdRef.current) {
        const cached = fullSessionsCacheRef.current.get(updated.id)
        const alreadySynced =
          Boolean(cached) &&
          cached!.updated_at === updated.updated_at &&
          cached!.stage === updated.stage &&
          cached!.active_stage_running === updated.active_stage_running &&
          cached!.last_error === updated.last_error

        setActiveSession((prev) =>
          prev && prev.id === updated.id
            ? {
                ...prev,
                title: updated.title,
                stage: updated.stage,
                active_stage_running: updated.active_stage_running,
                last_error: updated.last_error,
                updated_at: updated.updated_at,
                total_usage: updated.total_usage,
              }
            : prev,
        )

        if (!alreadySynced) {
          void selectSessionById(updated.id, {
            summary: updated,
            preserveFormEdits: Boolean(updated.active_stage_running),
            forceFetch: true,
          })
        }
      }
    }
  }, [liveSessionsById, selectSessionById])

  // Quietly reconcile sessions & lessons after SSE reconnects
  const activeSessionRef = useRef<RefinementSession | null>(activeSession)
  useEffect(() => {
    activeSessionRef.current = activeSession
  }, [activeSession])

  useEffect(() => {
    if (reconnectEpoch <= 0) return
    let canceled = false
    void Promise.all([api.listRefinementSessions(50), api.listRefinementLessons()])
      .then(([sessRes, lesRes]) => {
        if (canceled) return
        setSessions(sessRes.sessions)
        setLessons(lesRes.lessons)
        const currentId = activeSessionIdRef.current
        if (!currentId) return
        const latest = sessRes.sessions.find((s) => s.id === currentId)
        const prev = activeSessionRef.current
        if (
          latest &&
          (!prev ||
            latest.updated_at !== prev.updated_at ||
            latest.stage !== prev.stage ||
            latest.active_stage_running !== prev.active_stage_running)
        ) {
          void selectSessionById(latest.id, {
            summary: latest,
            preserveFormEdits: Boolean(latest.active_stage_running),
            forceFetch: true,
          })
        }
      })
      .catch(() => {
        // ignore transient reconnect sync errors
      })
    return () => {
      canceled = true
    }
  }, [reconnectEpoch, selectSessionById])

  // Tick elapsed seconds once per second while any session is running
  const hasAnyRunningSession = useMemo(
    () =>
      Boolean(creatingDraft) ||
      Object.keys(pendingStagesBySession).length > 0 ||
      sessions.some((s) => Boolean(s.active_stage_running)),
    [creatingDraft, pendingStagesBySession, sessions],
  )
  const [nowMs, setNowMs] = useState<number>(() => Date.now())
  useEffect(() => {
    if (!hasAnyRunningSession) return
    setNowMs(Date.now())
    const id = window.setInterval(() => {
      setNowMs(Date.now())
    }, 1000)
    return () => window.clearInterval(id)
  }, [hasAnyRunningSession])

  // Automatically fetch dry-run publish manifest when entering Step 3 (Publish)
  useEffect(() => {
    if (activeStep !== 3 || !activeSession?.draft || activeSession.publish_result) return
    const targetId = activeSession.id
    let canceled = false
    void api
      .publishRefinementSession(targetId, {
        queue_label: queueLabel,
        adr_mode: adrMode,
        dry_run: true,
      })
      .then((res) => {
        if (!canceled) {
          setDryRunState({ sessionId: targetId, plan: res.publish_result })
        }
      })
      .catch(() => {
        if (!canceled) {
          setDryRunState((prev) => (prev?.sessionId === targetId ? null : prev))
        }
      })
    return () => {
      canceled = true
    }
  }, [activeStep, activeSession?.id, activeSession?.draft, activeSession?.publish_result, queueLabel, adrMode])

  const upsertSessionInList = useCallback(
    (updated: RefinementSession, syncIfActive: boolean) => {
      fullSessionsCacheRef.current.set(updated.id, updated)
      const summary = toSessionSummary(updated)
      setSessions((prev) => {
        const exists = prev.some((s) => s.id === summary.id)
        if (!exists) return [summary, ...prev]
        return prev.map((s) => (s.id === summary.id ? summary : s))
      })
      if (syncIfActive) {
        syncFromSession(updated)
      }
    },
    [syncFromSession],
  )

  const resetDraft = (replaceUrl = false) => {
    draftTokenRef.current += 1
    activeSessionIdRef.current = null
    setActiveSession(null)
    setActiveStep(1)
    setIntakeTitle('')
    setIntakeBody('')
    setIntakeMode('idea')
    setRefinementDepth('fast')
    setGrillEnabled(false)
    setIntakeIssueNum('')
    setDecisionSelections({})
    setCustomAnswers({})
    setAdrMarkdown('')
    setGrillSelectedOption('')
    setGrillCustomAnswer('')
    setGrillFollowUpTopic('')
    setSelectedStoryKey('')
    setEditingStoryKey(null)
    setCustomRefinePrompt('')
    setNewEdgeCaseText('')
    setDraftErrorMsg(null)
    onSelectSession?.(null, replaceUrl ? { replace: true } : undefined)
  }

  const handleNewDraft = () => {
    resetDraft(false)
  }

  // Path B: Guided Spec (Grill Me) — runs deterministic grounding (0 Frontier tokens) then starts Grill Me inline on Step 1
  const handleStartGuidedSpec = async () => {
    const existingSess = activeSession
    const myDraftToken = existingSess ? null : ++draftTokenRef.current
    const startedAt = Date.now()
    const stageLabel = 'Grounding repo context & starting Guided Spec (Grill Me)...'

    setActiveStep(1)
    let targetSessionId: string | null = existingSess?.id ?? null
    let stageToken: number | null = null

    if (existingSess) {
      clearSessionNotice(existingSess.id)
      stageToken = beginPendingStage(existingSess.id, 1, 'clarifying', stageLabel, startedAt)
    } else {
      setDraftErrorMsg(null)
      setCreatingDraft({ token: myDraftToken!, startedAt })
    }

    let sess = existingSess
    try {
      const parsedIssue = intakeIssueNum.trim() ? Number.parseInt(intakeIssueNum.trim(), 10) : null
      if (!sess) {
        sess = await api.createRefinementSession({
          title: intakeTitle.trim() || (parsedIssue ? `Issue #${parsedIssue}` : 'New Feature'),
          raw_input: intakeBody,
          mode: intakeMode,
          refinement_depth: 'guided',
          source_issue_number: Number.isFinite(parsedIssue) ? parsedIssue : null,
          adr_policy: adrPolicy,
          sanitization_enabled: sanitizationEnabled,
          grill_enabled: true,
          provider,
          model,
          effort,
        })
        targetSessionId = sess.id
        stageToken = beginPendingStage(sess.id, 1, 'clarifying', stageLabel, startedAt)
        setCreatingDraft((prev) => (prev?.token === myDraftToken ? null : prev))
        const stillOnThisDraft =
          activeSessionIdRef.current === null && draftTokenRef.current === myDraftToken
        upsertSessionInList(sess, stillOnThisDraft)
        if (stillOnThisDraft) {
          onSelectSession?.(sess.id, { replace: true })
        }
      } else {
        sess = await api.updateRefinementSession(sess.id, {
          title: intakeTitle.trim() || sess.title,
          raw_input: intakeBody,
          mode: intakeMode,
          refinement_depth: 'guided',
          adr_policy: adrPolicy,
          sanitization_enabled: sanitizationEnabled,
          grill_enabled: true,
          provider,
          model,
          effort,
        })
        upsertSessionInList(sess, activeSessionIdRef.current === sess.id)
      }

      const grounded = await api.groundRefinementSession(sess.id, false)
      upsertSessionInList(grounded, activeSessionIdRef.current === grounded.id)

      const clarified = await api.clarifyRefinementSession(grounded.id, false)
      const stillViewing = activeSessionIdRef.current === clarified.id
      upsertSessionInList(clarified, stillViewing)
      if (stillViewing) {
        setActiveStep(1)
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Guided Spec interview failed to start'
      if (targetSessionId) {
        setSessionNotice(targetSessionId, { kind: 'error', message: msg })
      } else if (activeSessionIdRef.current === null && draftTokenRef.current === myDraftToken) {
        setDraftErrorMsg(msg)
      }
    } finally {
      if (myDraftToken !== null) {
        setCreatingDraft((prev) => (prev?.token === myDraftToken ? null : prev))
      }
      if (targetSessionId && stageToken !== null) {
        endPendingStage(targetSessionId, stageToken)
      }
    }
  }

  // Path A (Default): Quick Draft (1-Shot) — deterministic grounding (0 tok) -> 1 Frontier pass -> deterministic checks -> Review Draft (Step 2)
  const handleFastRefine = async (autoPublish = false) => {
    const prevStep = activeStep
    const existingSess = activeSession
    const myDraftToken = existingSess ? null : ++draftTokenRef.current
    const startedAt = Date.now()
    const stageLabel = 'Running Quick Draft (deterministic grounding → 1 Frontier call → checks)...'

    setActiveStep(2)
    let targetSessionId: string | null = existingSess?.id ?? null
    let stageToken: number | null = null

    if (existingSess) {
      clearSessionNotice(existingSess.id)
      stageToken = beginPendingStage(existingSess.id, 2, 'fast_refine', stageLabel, startedAt)
    } else {
      setDraftErrorMsg(null)
      setCreatingDraft({ token: myDraftToken!, startedAt })
    }

    let sess = existingSess
    try {
      const parsedIssue = intakeIssueNum.trim() ? Number.parseInt(intakeIssueNum.trim(), 10) : null
      if (!sess) {
        sess = await api.createRefinementSession({
          title: intakeTitle.trim() || (parsedIssue ? `Issue #${parsedIssue}` : 'New Story'),
          raw_input: intakeBody,
          mode: intakeMode,
          refinement_depth: 'fast',
          source_issue_number: Number.isFinite(parsedIssue) ? parsedIssue : null,
          adr_policy: adrPolicy,
          sanitization_enabled: sanitizationEnabled,
          grill_enabled: false,
          provider,
          model,
          effort,
        })
        targetSessionId = sess.id
        stageToken = beginPendingStage(sess.id, 2, 'fast_refine', stageLabel, startedAt)
        setCreatingDraft((prev) => (prev?.token === myDraftToken ? null : prev))
        const stillOnThisDraft =
          activeSessionIdRef.current === null && draftTokenRef.current === myDraftToken
        upsertSessionInList(sess, stillOnThisDraft)
        if (stillOnThisDraft) {
          onSelectSession?.(sess.id, { replace: true })
        }
      } else {
        sess = await api.updateRefinementSession(sess.id, {
          title: intakeTitle.trim() || sess.title,
          raw_input: intakeBody,
          mode: intakeMode,
          refinement_depth: 'fast',
          adr_policy: adrPolicy,
          sanitization_enabled: sanitizationEnabled,
          grill_enabled: false,
          provider,
          model,
          effort,
        })
        upsertSessionInList(sess, activeSessionIdRef.current === sess.id)
      }

      const refined = await api.fastRefineSession(sess.id, {
        async_run: false,
        auto_publish: autoPublish,
        queue_label: queueLabel,
      })
      const stillViewing = activeSessionIdRef.current === refined.id
      upsertSessionInList(refined, stillViewing)
      if (stillViewing) {
        setActiveStep(refined.stage === 'published' ? 3 : 2)
      }
      const storyCount = refined.draft?.stories.length ?? 0
      setSessionNotice(refined.id, {
        kind: 'info',
        message: refined.publish_result
          ? `Published ${storyCount} story card(s) to GitHub.`
          : refined.dor_report?.overall_passed
            ? `Drafted ${storyCount} human story card(s) — structural checks passed. Review and publish in 1 click.`
            : `Drafted ${storyCount} story card(s). Review structural check notices below before publishing.`,
      })
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Quick Draft failed'
      if (targetSessionId) {
        if (activeSessionIdRef.current === targetSessionId && !sess?.draft) {
          setActiveStep(prevStep)
        }
        setSessionNotice(targetSessionId, { kind: 'error', message: msg })
      } else if (activeSessionIdRef.current === null && draftTokenRef.current === myDraftToken) {
        setActiveStep(prevStep)
        setDraftErrorMsg(msg)
      }
    } finally {
      if (myDraftToken !== null) {
        setCreatingDraft((prev) => (prev?.token === myDraftToken ? null : prev))
      }
      if (targetSessionId && stageToken !== null) {
        endPendingStage(targetSessionId, stageToken)
      }
    }
  }

  const handleAnswerGrill = async (finishEarly = false) => {
    if (!activeSession) return
    const targetSessionId = activeSession.id
    const selectedOpt = grillSelectedOption
    const customAns = grillCustomAnswer
    clearSessionNotice(targetSessionId)
    const stageToken = beginPendingStage(
      targetSessionId,
      1,
      'clarifying',
      finishEarly
        ? 'Wrapping up Grill Me Q&A & locking decisions...'
        : 'Recording decision & preparing next Grill Me question...',
    )
    try {
      const updated = await api.answerRefinementGrill(
        targetSessionId,
        {
          selected_option_id: selectedOpt || null,
          custom_answer: customAns,
          finish_early: finishEarly,
        },
        false,
      )
      const stillViewing = activeSessionIdRef.current === targetSessionId
      upsertSessionInList(updated, stillViewing)
      if (stillViewing) {
        setActiveStep(1)
      }
      if (updated.refinement?.grill?.completed) {
        setSessionNotice(targetSessionId, {
          kind: 'info',
          message: finishEarly
            ? `Wrapped up Grill Me with ${updated.refinement.grill.exchanges.length} locked decision(s). Click Draft Stories when ready.`
            : `Alignment reached after ${updated.refinement.grill.exchanges.length} question(s). Click Draft Stories to generate your backlog.`,
        })
      }
    } catch (err) {
      setSessionNotice(targetSessionId, {
        kind: 'error',
        message: err instanceof Error ? err.message : 'Grill Me turn failed',
      })
    } finally {
      endPendingStage(targetSessionId, stageToken)
    }
  }

  const handleGrillFollowUp = async () => {
    if (!activeSession || !grillFollowUpTopic.trim()) return
    const targetSessionId = activeSession.id
    const followUp = grillFollowUpTopic.trim()
    clearSessionNotice(targetSessionId)
    const stageToken = beginPendingStage(
      targetSessionId,
      1,
      'clarifying',
      'Probing follow-up angle with Grill Me...',
    )
    try {
      const updated = await api.answerRefinementGrill(
        targetSessionId,
        {
          custom_answer: followUp,
          finish_early: false,
        },
        false,
      )
      const stillViewing = activeSessionIdRef.current === targetSessionId
      upsertSessionInList(updated, stillViewing)
      if (stillViewing) {
        setGrillFollowUpTopic('')
        setActiveStep(1)
      }
    } catch (err) {
      setSessionNotice(targetSessionId, {
        kind: 'error',
        message: err instanceof Error ? err.message : 'Follow-up Grill Me turn failed',
      })
    } finally {
      endPendingStage(targetSessionId, stageToken)
    }
  }

  const handleLockDecisionsAndSlice = async () => {
    if (!activeSession) return
    const targetSession = activeSession
    const targetSessionId = targetSession.id
    const prevStep = activeStep
    const selectionsSnapshot = decisionSelections
    const customAnswersSnapshot = customAnswers
    const adrModeSnapshot = adrMode
    const adrMarkdownSnapshot = adrMarkdown
    clearSessionNotice(targetSessionId)
    const stageToken = beginPendingStage(
      targetSessionId,
      2,
      'slicing',
      'Drafting concise human Stories & dependency DAG...',
    )
    setActiveStep(2)
    try {
      await api.submitRefinementDecisions(targetSessionId, {
        selections: selectionsSnapshot,
        custom_answers: customAnswersSnapshot,
        adr_mode_selected: adrModeSnapshot,
        adr_markdown: adrMarkdownSnapshot,
      })
      const sliced = await api.sliceRefinementSession(targetSessionId, false)
      const stillViewing = activeSessionIdRef.current === targetSessionId
      upsertSessionInList(sliced, stillViewing)
      if (stillViewing) {
        setActiveStep(2)
      }
      setSessionNotice(targetSessionId, {
        kind: 'info',
        message: `Drafted ${sliced.draft?.stories.length ?? 0} human story card(s) with acyclic DAG.`,
      })
    } catch (err) {
      if (activeSessionIdRef.current === targetSessionId && !targetSession.draft) {
        setActiveStep(prevStep)
      }
      setSessionNotice(targetSessionId, {
        kind: 'error',
        message: err instanceof Error ? err.message : 'Story drafting failed',
      })
    } finally {
      endPendingStage(targetSessionId, stageToken)
    }
  }

  const handleSurgicalRefine = async (action: string, instruction = '') => {
    if (!activeSession || !selectedStoryKey) return
    const targetSessionId = activeSession.id
    const targetStoryKey = selectedStoryKey
    clearSessionNotice(targetSessionId)
    const stageToken = beginPendingStage(
      targetSessionId,
      2,
      `refine:${targetStoryKey}`,
      `Updating ${targetStoryKey}...`,
    )
    try {
      const updated = await api.refineSessionStory(
        targetSessionId,
        targetStoryKey,
        action,
        instruction,
        false,
      )
      const stillViewing = activeSessionIdRef.current === targetSessionId
      upsertSessionInList(updated, stillViewing)
      if (stillViewing) {
        setCustomRefinePrompt('')
      }
      setSessionNotice(targetSessionId, {
        kind: 'info',
        message: `Updated ${targetStoryKey}.`,
      })
    } catch (err) {
      setSessionNotice(targetSessionId, {
        kind: 'error',
        message: err instanceof Error ? err.message : 'Story update failed',
      })
    } finally {
      endPendingStage(targetSessionId, stageToken)
    }
  }

  const handleStartEditStory = (story: DraftStory) => {
    setEditingStoryKey(story.key)
    setEditStoryTitle(story.title)
    setEditStoryGoal(story.problem_goal)
    setEditStoryContract(story.contract_spec)
    setEditStoryAcs(story.acceptance_criteria.join('\n'))
  }

  const handleSaveStoryEdits = async () => {
    if (!activeSession?.draft || !editingStoryKey) return
    const targetSessionId = activeSession.id
    const nextAcs = editStoryAcs
      .split('\n')
      .map((line) => line.replace(/^\s*[-*]\s*(\[[ xX]\]\s*)?/, '').trim())
      .filter(Boolean)
    const updatedStories = activeSession.draft.stories.map((st) =>
      st.key === editingStoryKey
        ? {
            ...st,
            title: editStoryTitle.trim() || st.title,
            problem_goal: editStoryGoal.trim() || st.problem_goal,
            contract_spec: editStoryContract.trim(),
            acceptance_criteria: nextAcs.length > 0 ? nextAcs : st.acceptance_criteria,
          }
        : st,
    )
    try {
      const updated = await api.updateRefinementSession(targetSessionId, {
        draft: { ...activeSession.draft, stories: updatedStories },
      })
      upsertSessionInList(updated, activeSessionIdRef.current === targetSessionId)
      setEditingStoryKey(null)
      setSessionNotice(targetSessionId, {
        kind: 'info',
        message: `Saved edits to ${editingStoryKey}.`,
      })
    } catch (err) {
      setSessionNotice(targetSessionId, {
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to save story edits',
      })
    }
  }

  const handleRemoveStoryInline = async (storyKey: string) => {
    if (!activeSession?.draft || activeSession.draft.stories.length <= 1) return
    const targetSessionId = activeSession.id
    const remaining = activeSession.draft.stories
      .filter((st) => st.key !== storyKey)
      .map((st) => ({
        ...st,
        depends_on_keys: st.depends_on_keys.filter((dk) => dk !== storyKey),
      }))
    try {
      const updated = await api.updateRefinementSession(targetSessionId, {
        draft: { ...activeSession.draft, stories: remaining },
      })
      const stillViewing = activeSessionIdRef.current === targetSessionId
      upsertSessionInList(updated, stillViewing)
      if (stillViewing) {
        if (editingStoryKey === storyKey) setEditingStoryKey(null)
        if (selectedStoryKey === storyKey && remaining.length > 0) {
          setSelectedStoryKey(remaining[0].key)
        }
      }
      setSessionNotice(targetSessionId, {
        kind: 'info',
        message: `Removed ${storyKey} from draft.`,
      })
    } catch (err) {
      setSessionNotice(targetSessionId, {
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to remove story',
      })
    }
  }

  const handleAddEdgeCaseInline = async () => {
    if (!activeSession?.draft || !selectedStoryKey || !newEdgeCaseText.trim()) return
    const targetSessionId = activeSession.id
    const updatedStories = activeSession.draft.stories.map((st) =>
      st.key === selectedStoryKey
        ? { ...st, adversarial_edge_cases: [...st.adversarial_edge_cases, newEdgeCaseText.trim()] }
        : st,
    )
    try {
      const updated = await api.updateRefinementSession(targetSessionId, {
        draft: { ...activeSession.draft, stories: updatedStories },
      })
      const stillViewing = activeSessionIdRef.current === targetSessionId
      upsertSessionInList(updated, stillViewing)
      if (stillViewing) {
        setNewEdgeCaseText('')
      }
    } catch (err) {
      setSessionNotice(targetSessionId, {
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to save edge case',
      })
    }
  }

  // Optional legacy cold-context DoR audit (only exposed under Advanced when enable_legacy_dor_audit is true)
  const handleRunDorAudit = async () => {
    if (!activeSession) return
    const targetSessionId = activeSession.id
    clearSessionNotice(targetSessionId)
    const stageToken = beginPendingStage(
      targetSessionId,
      2,
      'dor_audit',
      'Running legacy Cold-Context DoR Audit...',
    )
    try {
      const updated = await api.dorAuditRefinementSession(targetSessionId, false)
      upsertSessionInList(updated, activeSessionIdRef.current === targetSessionId)
      setSessionNotice(targetSessionId, {
        kind: 'info',
        message: updated.dor_report?.overall_passed
          ? 'Legacy Cold DoR Audit passed.'
          : `Legacy Cold DoR Audit flagged ${updated.dor_report?.failing_gate_count ?? 0} issue(s).`,
      })
    } catch (err) {
      setSessionNotice(targetSessionId, {
        kind: 'error',
        message: err instanceof Error ? err.message : 'DoR audit failed',
      })
    } finally {
      endPendingStage(targetSessionId, stageToken)
    }
  }

  const handlePublish = async () => {
    if (!activeSession) return
    const targetSession = activeSession
    const targetSessionId = targetSession.id
    const selectedQueueLabel = queueLabel
    const selectedAdrMode = adrMode
    clearSessionNotice(targetSessionId)
    const stageToken = beginPendingStage(
      targetSessionId,
      3,
      'publishing',
      `Publishing Stories to ${targetSession.repo_full_name}...`,
    )
    setActiveStep(3)
    try {
      const res = await api.publishRefinementSession(targetSessionId, {
        queue_label: selectedQueueLabel,
        adr_mode: selectedAdrMode,
        dry_run: false,
      })
      const stillViewing = activeSessionIdRef.current === targetSessionId
      upsertSessionInList(res.session, stillViewing)
      if (stillViewing) {
        setDryRunState({ sessionId: targetSessionId, plan: res.publish_result })
      }
      const linkedAuditNote = res.publish_result.linked_audit_id
        ? ` · linked ${
            res.publish_result.linked_audit_finding_ids?.length
              ? res.publish_result.linked_audit_finding_ids.join(', ')
              : res.publish_result.linked_audit_id
          } → Pending Fix`
        : ''
      setSessionNotice(targetSessionId, {
        kind: 'info',
        message:
          `Published ${res.publish_result.story_issues.length} story issue(s)` +
          (res.publish_result.epic_issue ? ` under Epic #${res.publish_result.epic_issue.number}` : '') +
          linkedAuditNote +
          '!',
      })
    } catch (err) {
      setSessionNotice(targetSessionId, {
        kind: 'error',
        message: err instanceof Error ? err.message : 'Publish failed',
      })
    } finally {
      endPendingStage(targetSessionId, stageToken)
    }
  }

  const handleDeleteSession = async (sessionId: string) => {
    try {
      await api.deleteRefinementSession(sessionId)
      onSessionDeleted?.(sessionId)
      appliedLiveSessionsRef.current.delete(sessionId)
      fullSessionsCacheRef.current.delete(sessionId)
      setPendingStagesBySession((prev) => {
        if (!(sessionId in prev)) return prev
        const next = { ...prev }
        delete next[sessionId]
        return next
      })
      clearSessionNotice(sessionId)
      setDryRunState((prev) => (prev?.sessionId === sessionId ? null : prev))

      const next = sessions.filter((s) => s.id !== sessionId)
      setSessions(next)
      if (activeSession?.id === sessionId) {
        if (next.length > 0) {
          const nextPending = pendingStagesBySession[next[0].id]
          const nextRunningStage = nextPending?.stageKey ?? next[0].active_stage_running
          const nextStep =
            nextPending?.step ??
            runningStageToStepNumber(nextRunningStage) ??
            stageToStepNumber(next[0].stage)
          void selectSessionById(next[0].id, { summary: next[0], targetStep: nextStep })
          onSelectSession?.(next[0].id, { replace: true })
        } else {
          resetDraft(true)
        }
      }
    } catch (err) {
      setGlobalNotice({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Failed to delete session',
      })
    }
  }

  const handleHarvestLessons = async () => {
    setHarvestingLessons(true)
    setLessonError(null)
    setLessonNotice(null)
    setGlobalBusyLabel('Scanning recent runs for recurring lessons...')
    try {
      const res = await api.harvestRefinementLessons()
      setLessons(res.lessons)
      const msg = `Scanned recent runs — ${res.lessons.length} total ${
        res.lessons.length === 1 ? 'lesson' : 'lessons'
      } tracked.`
      setLessonNotice(msg)
      setGlobalNotice({ kind: 'info', message: msg })
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Lesson harvest failed'
      setLessonError(msg)
      setGlobalNotice({ kind: 'error', message: msg })
    } finally {
      setHarvestingLessons(false)
      setGlobalBusyLabel(null)
    }
  }

  const handlePromoteLesson = async (lessonId: string) => {
    setLessonActionId(lessonId)
    setLessonError(null)
    setLessonNotice(null)
    try {
      const res = await api.promoteRefinementLesson(lessonId, true)
      setLessons((prev) => prev.map((l) => (l.id === lessonId ? res.lesson : l)))
      const msg = `Promoted "${res.lesson.title}" into repository invariants.`
      setLessonNotice(msg)
      setGlobalNotice({ kind: 'info', message: msg })
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Failed to promote lesson'
      setLessonError(msg)
      setGlobalNotice({ kind: 'error', message: msg })
    } finally {
      setLessonActionId(null)
    }
  }

  const handleDismissLesson = async (lessonId: string) => {
    setLessonActionId(lessonId)
    setLessonError(null)
    setLessonNotice(null)
    try {
      const res = await api.dismissRefinementLesson(lessonId)
      setLessons((prev) => prev.map((l) => (l.id === lessonId ? res.lesson : l)))
      setLessonNotice(`Dismissed "${res.lesson.title}".`)
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Failed to dismiss lesson'
      setLessonError(msg)
      setGlobalNotice({ kind: 'error', message: msg })
    } finally {
      setLessonActionId(null)
    }
  }

  const handleScaffoldOverlay = async (openPr = false) => {
    setGlobalBusyLabel(
      openPr ? 'Opening Repo Overlay PR...' : 'Scaffolding starter repo overlay...',
    )
    try {
      const res = await api.scaffoldRefinementOverlay(openPr)
      setScaffoldPreview({ path: res.path, content: res.content, pr_url: res.pr_url })
      if (res.pr_url) {
        setGlobalNotice({ kind: 'info', message: `Opened Repo Overlay PR: ${res.pr_url}` })
      }
    } catch (err) {
      setGlobalNotice({
        kind: 'error',
        message: err instanceof Error ? err.message : 'Overlay scaffold failed',
      })
    } finally {
      setGlobalBusyLabel(null)
    }
  }

  const lessonCounts = useMemo(() => {
    let pending = 0
    let promoted = 0
    let dismissed = 0
    for (const l of lessons) {
      if (l.status === 'pending') pending += 1
      else if (l.status === 'promoted') promoted += 1
      else if (l.status === 'dismissed') dismissed += 1
    }
    return { all: lessons.length, pending, promoted, dismissed }
  }, [lessons])

  const pendingLessonsCount = lessonCounts.pending

  const visibleLessons = useMemo(
    () =>
      lessonFilter === 'all' ? lessons : lessons.filter((l) => l.status === lessonFilter),
    [lessons, lessonFilter],
  )

  const activeSessionId = activeSession?.id ?? null
  const activePendingStage: PendingStageState | null = activeSessionId
    ? (pendingStagesBySession[activeSessionId] ?? null)
    : creatingDraft
      ? {
          token: creatingDraft.token,
          step: activeStep,
          stageKey: activeStep === 1 ? 'clarifying' : 'fast_refine',
          label:
            activeStep === 1
              ? 'Grounding repo context & starting Guided Spec (Grill Me)...'
              : 'Running Quick Draft (deterministic grounding → 1 Frontier call → checks)...',
          startedAt: creatingDraft.startedAt,
        }
      : null

  const serverRunningStage = activeSession?.active_stage_running ?? null
  const activeRunningStageKey = activePendingStage?.stageKey ?? serverRunningStage
  const runningStep =
    activePendingStage?.step ?? runningStageToStepNumber(serverRunningStage)
  const effectiveBusyLabel =
    activePendingStage?.label ??
    (serverRunningStage ? runningStageDefaultLabel(serverRunningStage) : null)
  const isBusy = effectiveBusyLabel !== null

  const activeStartedAt =
    activePendingStage?.startedAt ??
    (activeSessionId ? liveStageStartedAtById?.[activeSessionId] : undefined) ??
    parseRunningStageStartMs(activeSession)
  const busyElapsedSec =
    isBusy && activeStartedAt !== null && activeStartedAt !== undefined
      ? Math.max(0, Math.floor((nowMs - activeStartedAt) / 1000))
      : 0

  const activeLiveActivities = useMemo(() => {
    if (!activeSessionId) return []
    const items = liveActivitiesById?.[activeSessionId] ?? []
    if (!activeRunningStageKey) return items
    const expectedStages =
      activeRunningStageKey === 'fast_refine'
        ? new Set(['fast_refine', 'grounding', 'slicing', 'dor_audit'])
        : new Set([activeRunningStageKey])
    return items.filter((act) => !act.stage || expectedStages.has(act.stage))
  }, [activeSessionId, activeRunningStageKey, liveActivitiesById])

  const activeNotice: SessionNotice | null = activeSessionId
    ? (sessionNotices[activeSessionId] ?? null)
    : draftErrorMsg
      ? { kind: 'error', message: draftErrorMsg }
      : null

  const activeServerError =
    activeSession?.last_error &&
    !isBusy &&
    dismissedServerErrors[activeSession.id] !== activeSession.last_error &&
    !(activeNotice?.kind === 'error' && activeNotice.message === activeSession.last_error)
      ? activeSession.last_error
      : null

  const runningSessionCount = useMemo(
    () =>
      sessions.filter(
        (s) => Boolean(pendingStagesBySession[s.id] || s.active_stage_running),
      ).length + (creatingDraft ? 1 : 0),
    [sessions, pendingStagesBySession, creatingDraft],
  )

  const dorFails = activeSession?.dor_report?.failing_gate_count ?? 0
  const dorWarns = activeSession?.dor_report?.warning_gate_count ?? 0
  const healthIssues = useMemo(() => {
    if (!activeSession?.dor_report) return []
    const items: { storyKey: string; status: 'fail' | 'warn'; evidence: string; fixHint: string }[] = []
    for (const sr of activeSession.dor_report.stories) {
      for (const g of sr.gates) {
        if (g.status === 'fail' || g.status === 'warn') {
          items.push({
            storyKey: sr.story_key,
            status: g.status,
            evidence: g.evidence,
            fixHint: g.fix_hint,
          })
        }
      }
    }
    return items
  }, [activeSession?.dor_report])

  const selectedStory: DraftStory | null = useMemo(() => {
    if (!activeSession?.draft || activeSession.draft.stories.length === 0) return null
    return (
      activeSession.draft.stories.find((s) => s.key === selectedStoryKey) ??
      activeSession.draft.stories[0]
    )
  }, [activeSession?.draft, selectedStoryKey])

  // Compute interactive SVG DAG layout for Step 2 (Review Draft)
  const dagLayout = useMemo(() => {
    const stories = activeSession?.draft?.stories ?? []
    const waves = new Map<number, DraftStory[]>()
    for (const s of stories) {
      const w = s.wave || 1
      const bucket = waves.get(w) ?? []
      bucket.push(s)
      waves.set(w, bucket)
    }
    const waveNums = Array.from(waves.keys()).sort((a, b) => a - b)
    const colW = 216
    const rowH = 92
    const nodePos = new Map<string, { x: number; y: number; w: number; h: number }>()
    let maxRows = 1
    waveNums.forEach((w, cIdx) => {
      const list = waves.get(w) ?? []
      if (list.length > maxRows) maxRows = list.length
      list.forEach((s, rIdx) => {
        nodePos.set(s.key, { x: 20 + cIdx * colW, y: 34 + rIdx * rowH, w: 180, h: 68 })
      })
    })
    return {
      stories,
      waves,
      waveNums,
      nodePos,
      svgW: Math.max(520, waveNums.length * colW + 24),
      svgH: Math.max(150, maxRows * rowH + 48),
      colW,
    }
  }, [activeSession?.draft?.stories])

  if (loading) {
    return (
      <div className="panel">
        <div className="panel-body" style={{ color: 'var(--text-muted)', display: 'flex', alignItems: 'center', gap: 8 }}>
          <Loader2 size={15} className="spin" />
          <span>Loading Backlog Intake for {activeRepo}...</span>
        </div>
      </div>
    )
  }

  const isGuidedPath = refinementDepth === 'guided' || refinementDepth === 'full' || grillEnabled
  const isFastRefining = activeRunningStageKey === 'fast_refine'
  const showStageProgressView =
    runningStep === activeStep &&
    Boolean(STAGE_PROGRESS_COPY[activeStep]) &&
    ((activeStep === 2 && (isFastRefining || !activeSession?.draft)) ||
      (activeStep === 1 && !activeSession?.refinement) ||
      activeStep === 3)
  const activeStageProgressCopy = STAGE_PROGRESS_COPY[activeStep]
  const runningStageActivities = (() => {
    const stageKeys =
      activeStep === 2
        ? new Set(['fast_refine', 'grounding', 'slicing', 'dor_audit'])
        : activeStep === 1
          ? new Set(['grounding', 'clarifying'])
          : new Set(['publish', 'publishing'])
    const filteredLive = activeLiveActivities.filter(
      (act) => !act.stage || stageKeys.size === 0 || stageKeys.has(act.stage),
    )
    if (filteredLive.length > 0) return filteredLive.slice(-6)
    const matched = (activeSession?.activities ?? []).filter((act) => stageKeys.has(act.stage))
    if (matched.length === 0) return []
    let startIdx = 0
    for (let i = matched.length - 1; i >= 0; i -= 1) {
      if (matched[i].kind === 'stage' && matched[i].status === 'running') {
        startIdx = i
        break
      }
    }
    return matched.slice(startIdx).slice(-6)
  })()

  const sessionActivityList =
    activeLiveActivities.length > 0
      ? activeLiveActivities
      : (activeSession?.activities ?? [])

  const dockTabs: EdgeDockTab<RefineDockTab>[] = [
    {
      id: 'drafts',
      buttonId: 'btn-refine-sessions-dock',
      label: 'Drafts',
      title: 'Intake & refinement drafts',
      panelTitle: `Drafts (${sessions.length})`,
      panelAriaLabel: 'Saved intake drafts',
      icon: <Layers size={13} />,
      count: sessions.length,
      alert: runningSessionCount > 0,
      headerRight: (
        <button
          type="button"
          className="btn btn-sm btn-primary"
          onClick={() => {
            handleNewDraft()
            setActiveDock(null)
          }}
        >
          <Plus size={12} />
          <span>New</span>
        </button>
      ),
      render: () => (
        <div
          className="refine-rail-list cockpit-dock-scroll"
          style={{ padding: 0, maxHeight: 'none' }}
        >
          {sessions.length === 0 ? (
            <div className="refine-empty-rail">
              No intake drafts for this repo yet. Describe a feature, bug, or audit finding in the
              workspace!
            </div>
          ) : (
            sessions.map((sess) => {
              const isSel = activeSession?.id === sess.id
              const sessPending = pendingStagesBySession[sess.id] ?? null
              const sessRunningStage = sessPending?.stageKey ?? sess.active_stage_running ?? null
              const sessHasError =
                !sessRunningStage &&
                (sessionNotices[sess.id]?.kind === 'error' || Boolean(sess.last_error))
              const targetStep =
                sessPending?.step ??
                runningStageToStepNumber(sessRunningStage) ??
                stageToStepNumber(sess.stage)
              return (
                <div
                  key={sess.id}
                  className={`refine-session-card ${isSel ? 'active' : ''}`}
                  onClick={() => {
                    void selectSessionById(sess.id, { summary: sess, targetStep })
                    onSelectSession?.(sess.id)
                  }}
                  role="button"
                  tabIndex={0}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      void selectSessionById(sess.id, { summary: sess, targetStep })
                      onSelectSession?.(sess.id)
                    }
                  }}
                >
                  <div className="refine-session-top">
                    <span className="refine-session-title">{sess.title}</span>
                    <button
                      type="button"
                      className="refine-icon-btn"
                      title={
                        sessRunningStage ? 'Cancel running step before deleting' : 'Delete draft'
                      }
                      disabled={Boolean(sessRunningStage)}
                      onClick={(e) => {
                        e.stopPropagation()
                        void handleDeleteSession(sess.id)
                      }}
                    >
                      <Trash2 size={12} />
                    </button>
                  </div>
                  <div className="refine-session-meta mono">
                    {sessRunningStage ? (
                      <span className="refine-session-running">
                        <Loader2 size={10} className="spin" />
                        <span>{sessRunningStage}…</span>
                      </span>
                    ) : sessHasError ? (
                      <span
                        className="refine-session-error"
                        title={sessionNotices[sess.id]?.message ?? sess.last_error ?? 'Failed'}
                      >
                        <AlertTriangle size={10} />
                        <span>{sess.stage} · error</span>
                      </span>
                    ) : (
                      <span>
                        {sess.stage === 'published'
                          ? 'published'
                          : sess.story_count > 0
                            ? 'draft ready'
                            : sess.stage}
                      </span>
                    )}
                    <span>
                      {sess.story_count > 0 ? `${sess.story_count} stories` : sess.mode}
                    </span>
                  </div>
                </div>
              )
            })
          )}
        </div>
      ),
    },
    {
      id: 'activity',
      buttonId: 'btn-refine-activity-dock',
      label: 'Activity',
      title: 'Session activity stream & grounding context',
      panelTitle: `Activity & Context (${sessionActivityList.length})`,
      panelAriaLabel: 'Refinement session activity and grounding context',
      icon: <Activity size={13} />,
      count: sessionActivityList.length,
      muted: sessionActivityList.length === 0 && !activeSession?.grounding,
      render: () => (
        <div
          className="cockpit-dock-scroll"
          style={{ display: 'flex', flexDirection: 'column', gap: 12 }}
        >
          {sessionActivityList.length === 0 ? (
            <div className="refine-empty-rail">
              No live or recorded activity events for the current draft yet.
            </div>
          ) : (
            <div className="refine-running-log mono" style={{ borderTop: 'none', paddingTop: 0 }}>
              {sessionActivityList.map((act, i) => (
                <div key={`${act.timestamp}-${i}`} className="refine-running-log-row">
                  <span className="refine-muted">[{act.kind}]</span>
                  <span>{act.label}</span>
                </div>
              ))}
            </div>
          )}

          {activeSession?.grounding && (
            <details className="lesson-test-details">
              <summary>Repository Grounding Snapshot (JSON)</summary>
              <pre className="refine-code-block mono" style={{ maxHeight: 320, overflow: 'auto' }}>
                {JSON.stringify(activeSession.grounding, null, 2)}
              </pre>
            </details>
          )}
        </div>
      ),
    },
  ]

  return (
    <section
      className="cockpit-shell cockpit-viewport-shell"
      id="refinement-studio-view"
      aria-label="Backlog intake and refinement studio"
    >
      <div className="cockpit-cluster cockpit-viewport-frame">
        {/* Band 1: Header + Pop-Down Advanced Overlay */}
        <header className="cockpit-annunciator-bar" style={{ position: 'relative' }}>
          <div className="cockpit-annunciator-row1">
            <div className="cockpit-identity">
              <strong className="cockpit-issue-title">Backlog Intake</strong>
              {activeSession && (
                <span className="badge badge-cobalt" title={activeSession.title}>
                  {activeSession.title.length > 36
                    ? `${activeSession.title.slice(0, 36)}…`
                    : activeSession.title}
                </span>
              )}
              <span className="mono refine-meta-text">
                {context?.default_branch ?? 'main'}@{context?.base_sha || 'HEAD'}
              </span>
              {activeSession && (
                <span className="mono refine-meta-text">
                  ·{' '}
                  {(
                    activeSession.total_usage.prompt_tokens +
                    activeSession.total_usage.completion_tokens
                  ).toLocaleString()}{' '}
                  tok · ${activeSession.total_usage.estimated_cost_usd.toFixed(2)}
                </span>
              )}
              {runningSessionCount > 0 && (
                <span className="refine-pill running mono" style={{ fontSize: 10.5, padding: '1px 6px' }}>
                  <Loader2 size={10} className="spin" />
                  <span>{runningSessionCount} running</span>
                </span>
              )}
              {demoMode && <span className="demo-tag">Mock Frontier</span>}
            </div>

            <div className="cockpit-actions-row">
              <button
                type="button"
                id="btn-new-refine-session"
                className="btn btn-sm btn-primary"
                onClick={handleNewDraft}
              >
                <Plus size={12} />
                <span>New Draft</span>
              </button>
              <button
                type="button"
                className={`btn btn-sm ${activeDock === 'drafts' ? 'btn-primary' : ''}`}
                onClick={() => toggleDock('drafts')}
                title="Open saved intake drafts in right dock"
              >
                <Layers size={12} />
                <span>Drafts</span>
                <span className="mono">{sessions.length}</span>
              </button>
              {pendingLessonsCount > 0 && (
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => setLessonsOpen(true)}
                  title="Review harvested lessons"
                >
                  <BookOpen size={12} />
                  <span>Lessons</span>
                  <span className="refine-badge warn">{pendingLessonsCount}</span>
                </button>
              )}
              <button
                type="button"
                id="btn-refine-advanced"
                className={`btn btn-sm ${advancedOpen ? 'btn-primary' : 'btn-ghost'}`}
                aria-expanded={advancedOpen}
                onClick={() => setAdvancedOpen((prev) => !prev)}
              >
                <SlidersHorizontal size={12} />
                <span>Advanced</span>
                <ChevronDown
                  size={12}
                  style={{
                    transform: advancedOpen ? 'rotate(180deg)' : undefined,
                    transition: 'transform 120ms ease',
                  }}
                />
              </button>
            </div>
          </div>

          {/* Pop-Down Advanced Overlay */}
          {advancedOpen && (
            <div
              className="cockpit-stage-overlay"
              role="region"
              aria-label="Advanced intake options"
            >
              <div className="cockpit-stage-overlay-head">
                <div className="cockpit-stage-overlay-title">
                  <SlidersHorizontal size={13} />
                  <span>Advanced Provider &amp; Grounding Options</span>
                </div>
                <button
                  type="button"
                  className="btn btn-sm btn-ghost"
                  onClick={() => setAdvancedOpen(false)}
                >
                  <X size={13} />
                  <span>Close</span>
                </button>
              </div>
              <div className="cockpit-stage-overlay-body refine-stage-body">
                <div className="refine-options-grid">
                  <div className="refine-field">
                    <label htmlFor="refine-provider">Frontier Provider</label>
                    <select
                      id="refine-provider"
                      className="refine-select mono"
                      value={provider}
                      onChange={(e) => {
                        setProvider(e.target.value)
                        const found = context?.providers.find((p) => p.name === e.target.value)
                        if (found) {
                          setModel(found.default_model)
                          if (found.default_effort) setEffort(found.default_effort)
                        }
                      }}
                    >
                      {(context?.providers ?? []).map((p) => (
                        <option key={p.name} value={p.name}>
                          {p.name} {p.available ? '✓' : '(unavailable)'}
                        </option>
                      ))}
                    </select>
                  </div>

                  <div className="refine-field">
                    <label htmlFor="refine-model">Model &amp; Effort</label>
                    <div style={{ display: 'flex', gap: 6 }}>
                      <input
                        id="refine-model"
                        type="text"
                        className="refine-input mono"
                        placeholder="default"
                        value={model}
                        onChange={(e) => setModel(e.target.value)}
                      />
                      <select
                        aria-label="Reasoning effort"
                        className="refine-select mono"
                        style={{ width: 96 }}
                        value={effort}
                        onChange={(e) => setEffort(e.target.value)}
                      >
                        <option value="low">low</option>
                        <option value="medium">medium</option>
                        <option value="high">high</option>
                        <option value="xhigh">xhigh</option>
                        <option value="max">max</option>
                      </select>
                    </div>
                  </div>

                  <div className="refine-field">
                    <label htmlFor="refine-issue-num">Import Existing Issue # (Optional)</label>
                    <input
                      id="refine-issue-num"
                      type="number"
                      className="refine-input mono"
                      placeholder="e.g. 42"
                      value={intakeIssueNum}
                      onChange={(e) => {
                        setIntakeIssueNum(e.target.value)
                        if (e.target.value.trim()) {
                          setIntakeMode('existing_issue')
                        } else if (intakeMode === 'existing_issue') {
                          setIntakeMode('idea')
                        }
                      }}
                    />
                  </div>
                </div>

                <div className="refine-context-pills" style={{ flexWrap: 'wrap', gap: 8 }}>
                  <span className="refine-pill">
                    <span
                      className={`refine-dot ${context?.agent_files.length ? 'ok' : 'muted'}`}
                    />
                    <span className="mono">
                      {context?.agent_files.length ? context.agent_files.join(', ') : 'No AGENTS.md'}
                    </span>
                  </span>
                  <span className="refine-pill">
                    <span className={`refine-dot ${context?.factory_yml_found ? 'ok' : 'warn'}`} />
                    <span className="mono">
                      .vibefab.yml ({context?.detected_stack ?? 'generic'})
                    </span>
                  </span>
                  <span className="refine-pill">
                    <span className={`refine-dot ${context?.overlay_skill ? 'ok' : 'muted'}`} />
                    <span className="mono">
                      {context?.overlay_skill
                        ? `Overlay: ${context.overlay_skill.name}`
                        : 'Core skills'}
                    </span>
                  </span>
                  <label className="refine-checkbox-row" style={{ margin: 0 }}>
                    <input
                      type="checkbox"
                      checked={sanitizationEnabled}
                      onChange={(e) => setSanitizationEnabled(e.target.checked)}
                    />
                    <span>Clean-Room Sanitization Scan</span>
                  </label>
                </div>

                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
                  <button
                    type="button"
                    id="btn-refine-lessons"
                    className="btn btn-sm"
                    onClick={() => {
                      setAdvancedOpen(false)
                      setLessonsOpen(true)
                    }}
                  >
                    <BookOpen size={13} />
                    <span>Lessons</span>
                    {pendingLessonsCount > 0 && (
                      <span className="refine-badge warn">{pendingLessonsCount}</span>
                    )}
                  </button>
                  {!context?.overlay_skill && (
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => void handleScaffoldOverlay(false)}
                      disabled={globalBusyLabel !== null}
                    >
                      <Wand2 size={12} />
                      <span>Scaffold Repo Overlay</span>
                    </button>
                  )}
                  {activeSession?.grounding && (
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => setShowGroundingJson((prev) => !prev)}
                    >
                      <Code2 size={12} />
                      <span>
                        {showGroundingJson ? 'Hide Grounding JSON' : 'Inspect Grounding JSON'}
                      </span>
                    </button>
                  )}
                  {context?.enable_legacy_dor_audit && activeSession?.draft && (
                    <button
                      type="button"
                      id="btn-run-legacy-dor"
                      className="btn btn-sm"
                      disabled={isBusy}
                      onClick={() => void handleRunDorAudit()}
                    >
                      <ShieldCheck size={12} />
                      <span>Run Readiness Audit</span>
                    </button>
                  )}
                </div>

                {showGroundingJson && activeSession?.grounding && (
                  <pre className="refine-code-block mono" style={{ maxHeight: 200, overflow: 'auto' }}>
                    {JSON.stringify(activeSession.grounding, null, 2)}
                  </pre>
                )}
              </div>
            </div>
          )}
        </header>

        {/* Band 2: 3-Step Backlog Intake Stepper */}
        <nav className="refine-stepper cockpit-refine-stepper" aria-label="Backlog intake steps">
          {STAGES.map((st, idx) => {
            const isCurrent = activeStep === st.id
            const isRunning = runningStep === st.id
            const currentStageNum = activeSession ? stageToStepNumber(activeSession.stage) : 1
            const highestReachedStep = Math.max(currentStageNum, runningStep ?? 1)
            const isDone =
              (Boolean(activeSession) || runningStep !== null) &&
              !isRunning &&
              (activeSession?.stage === 'published' || st.id < highestReachedStep)
            const blockedByRunningStage = runningStep !== null && st.id > runningStep
            const canJump =
              !blockedByRunningStage &&
              (st.id === 1 ||
                isRunning ||
                (st.id === 2 && Boolean(activeSession?.draft)) ||
                (st.id === 3 && Boolean(activeSession?.draft)))

            return (
              <div key={st.id} className="refine-step-item">
                <button
                  type="button"
                  id={`refine-step-${st.id}`}
                  disabled={!canJump}
                  aria-current={isCurrent ? 'step' : undefined}
                  className={`refine-step-btn ${isCurrent ? 'active' : ''} ${isRunning ? 'running' : ''} ${isDone ? 'done' : ''}`}
                  onClick={() => setActiveStep(st.id)}
                >
                  <span className="refine-step-num">
                    {isRunning ? (
                      <Loader2 size={12} className="spin" />
                    ) : isDone && !isCurrent ? (
                      '✓'
                    ) : (
                      st.id
                    )}
                  </span>
                  <span className="refine-step-copy">
                    <span className="refine-step-title">
                      {st.label}
                      {st.id === 2 && !isRunning && activeSession?.dor_report && dorFails > 0 && (
                        <span
                          className="refine-badge error"
                          title={`${dorFails} structural check issue(s)`}
                        >
                          {dorFails}
                        </span>
                      )}
                      {st.id === 2 &&
                        !isRunning &&
                        activeSession?.dor_report &&
                        dorFails === 0 &&
                        dorWarns > 0 && (
                          <span className="refine-badge warn" title={`${dorWarns} warning(s)`}>
                            {dorWarns}
                          </span>
                        )}
                    </span>
                    <span className="refine-step-skill">{st.subtitle}</span>
                  </span>
                </button>
                {idx < STAGES.length - 1 && (
                  <div
                    className={`refine-step-line ${st.id < highestReachedStep && !(runningStep !== null && st.id >= runningStep) ? 'done' : ''}`}
                  />
                )}
              </div>
            )
          })}
        </nav>

        {/* Band 3: Full-Width Scrollable Workspace */}
        <div className="cockpit-refine-workspace">
          {/* Banners */}
          {globalBusyLabel && (
            <div className="alert-banner info" role="status">
              <span style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <Loader2 size={14} className="spin" />
                <span>{globalBusyLabel}</span>
              </span>
            </div>
          )}
          {effectiveBusyLabel && (
            <div
              className="alert-banner info"
              role="status"
              style={{ flexDirection: 'column', alignItems: 'stretch', gap: 8 }}
            >
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 8,
                }}
              >
                <span style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <Loader2 size={14} className="spin" />
                  <span>{effectiveBusyLabel}</span>
                  <span className="mono" style={{ opacity: 0.75, fontSize: 11 }}>
                    ({busyElapsedSec}s)
                  </span>
                </span>
                {activeSession && (
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    onClick={() => void api.cancelRefinementSession(activeSession.id)}
                  >
                    Cancel
                  </button>
                )}
              </div>
              {activeLiveActivities.length > 0 && (
                <div
                  className="mono"
                  style={{
                    fontSize: 11,
                    lineHeight: 1.5,
                    opacity: 0.9,
                    borderTop: '1px solid rgba(148, 163, 184, 0.2)',
                    paddingTop: 6,
                    display: 'flex',
                    flexDirection: 'column',
                    gap: 2,
                  }}
                >
                  {activeLiveActivities.slice(-5).map((act, i) => (
                    <div
                      key={`${act.timestamp}-${i}`}
                      style={{
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      <span style={{ opacity: 0.65 }}>[{act.kind}]</span> {act.label}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
          {globalNotice && (
            <div
              className={`alert-banner ${globalNotice.kind === 'error' ? 'error' : 'info'}`}
              role={globalNotice.kind === 'error' ? 'alert' : 'status'}
            >
              <span>{globalNotice.message}</span>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => setGlobalNotice(null)}
                aria-label="Dismiss notification"
              >
                <X size={13} />
              </button>
            </div>
          )}
          {activeNotice && (
            <div
              className={`alert-banner ${activeNotice.kind === 'error' ? 'error' : 'info'}`}
              role={activeNotice.kind === 'error' ? 'alert' : 'status'}
            >
              <span>{activeNotice.message}</span>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => {
                  if (activeSessionId) {
                    clearSessionNotice(activeSessionId)
                  } else {
                    setDraftErrorMsg(null)
                  }
                }}
                aria-label={activeNotice.kind === 'error' ? 'Dismiss error' : 'Dismiss notice'}
              >
                <X size={13} />
              </button>
            </div>
          )}
          {activeServerError && activeSession && (
            <div className="alert-banner error" role="alert">
              <span>{activeServerError}</span>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() =>
                  setDismissedServerErrors((prev) => ({
                    ...prev,
                    [activeSession.id]: activeServerError,
                  }))
                }
                aria-label="Dismiss error"
              >
                <X size={13} />
              </button>
            </div>
          )}

          {/* Active Step Workspace (100% full width) */}
          <div className="refine-workspace">
          {/* IN-PROGRESS VIEW */}
          {showStageProgressView && activeStageProgressCopy && (
            <section className="panel">
              <div className="panel-header">
                <div>
                  <h2 className="panel-title">{activeStageProgressCopy.title}</h2>
                  <p className="refine-subtitle">{activeStageProgressCopy.subtitle}</p>
                </div>
                <span className="refine-pill running mono">
                  <Loader2 size={12} className="spin" />
                  <span>Running</span>
                </span>
              </div>
              <div className="panel-body refine-stage-body">
                <div className="refine-running-card">
                  <div className="refine-running-head">
                    <Loader2 size={18} className="spin" />
                    <div>
                      <div style={{ fontWeight: 600, fontSize: 13.5 }}>
                        {effectiveBusyLabel ?? 'Working...'}
                      </div>
                      <div className="refine-muted mono" style={{ fontSize: 12, marginTop: 2 }}>
                        {provider}/{model} ({effort}) ·{' '}
                        {activeSession?.repo_full_name ?? activeRepo}
                      </div>
                    </div>
                  </div>

                  {runningStageActivities.length > 0 && (
                    <div className="refine-running-log mono">
                      {runningStageActivities.map((act, i) => (
                        <div key={`${act.timestamp}-${i}`} className="refine-running-log-row">
                          <span className="refine-muted">{act.kind}</span>
                          <span>{act.label}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                <div className="refine-footer-bar">
                  <button
                    type="button"
                    className="btn"
                    onClick={() => setActiveStep(Math.max(1, activeStep - 1))}
                  >
                    {activeStageProgressCopy.backLabel}
                  </button>
                  {activeSession && (
                    <button
                      type="button"
                      className="btn"
                      onClick={() => void api.cancelRefinementSession(activeSession.id)}
                    >
                      Cancel
                    </button>
                  )}
                </div>
              </div>
            </section>
          )}

          {/* STEP 1: DESCRIBE (2-Path Intake + Inline Guided Spec / Grill Me) */}
          {activeStep === 1 && !showStageProgressView && (
            <div className="refine-stage-body">
              <section className="panel">
                <div className="panel-header">
                  <div>
                    <h2 className="panel-title">1. Describe</h2>
                    <p className="refine-subtitle">
                      Turn a bug, audit finding, or feature idea into concise human-sized GitHub
                      Stories. VibeFab&apos;s Planner &amp; Multi-Step Build handle internal code
                      steps automatically.
                    </p>
                  </div>
                </div>
                <div className="panel-body refine-form">
                  {/* 2-Path Selector Cards */}
                  <div className="refine-path-grid" role="radiogroup" aria-label="Intake workflow">
                    <button
                      type="button"
                      id="btn-path-quick-draft"
                      role="radio"
                      aria-checked={!isGuidedPath}
                      className={`refine-path-card ${!isGuidedPath ? 'selected' : ''}`}
                      onClick={() => {
                        setRefinementDepth('fast')
                        setGrillEnabled(false)
                      }}
                    >
                      <div className="refine-path-head">
                        <span style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
                          <Zap size={14} />
                          <span>Quick Draft (1-Shot)</span>
                        </span>
                        <span className="refine-pill mono">Default</span>
                      </div>
                      <p className="refine-path-desc">
                        Best for bugs, audit findings, and clear features. Deterministic repo
                        grounding (0 tok) + 1 Frontier pass → ready to publish.
                      </p>
                    </button>

                    <button
                      type="button"
                      id="btn-path-guided-spec"
                      role="radio"
                      aria-checked={isGuidedPath}
                      className={`refine-path-card ${isGuidedPath ? 'selected' : ''}`}
                      onClick={() => {
                        setRefinementDepth('guided')
                        setGrillEnabled(true)
                      }}
                    >
                      <div className="refine-path-head">
                        <span style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
                          <MessageSquare size={14} />
                          <span>Guided Spec (Grill Me)</span>
                        </span>
                        <span className="refine-pill mono">Optional Q&amp;A</span>
                      </div>
                      <p className="refine-path-desc">
                        Best for ambiguous features or brand-new specs. Settle 3–5 sharp design
                        decisions (+ optional 1-page ADR) before drafting.
                      </p>
                    </button>
                  </div>

                  <div className="refine-mode-row">
                    {INTAKE_MODES.map((m) => (
                      <button
                        key={m.value}
                        type="button"
                        className={`btn btn-sm ${intakeMode === m.value ? 'btn-primary' : ''}`}
                        onClick={() => setIntakeMode(m.value)}
                      >
                        {m.label}
                      </button>
                    ))}
                    {intakeMode === 'existing_issue' && intakeIssueNum && (
                      <span className="refine-pill mono">Imported Issue #{intakeIssueNum}</span>
                    )}
                  </div>

                  <div className="refine-field">
                    <label htmlFor="refine-title">Title</label>
                    <input
                      id="refine-title"
                      type="text"
                      className="refine-input"
                      placeholder="e.g. Google Drive Storage Driver or Fix OAuth token refresh retry"
                      value={intakeTitle}
                      onChange={(e) => setIntakeTitle(e.target.value)}
                    />
                  </div>

                  <div className="refine-field">
                    <label htmlFor="refine-body">Details, Constraints, or Context</label>
                    <textarea
                      id="refine-body"
                      rows={5}
                      className="refine-textarea"
                      placeholder="Describe the goal, behavior, edge cases, or paste an audit finding / bug report..."
                      value={intakeBody}
                      onChange={(e) => setIntakeBody(e.target.value)}
                    />
                  </div>

                  {isGuidedPath && (
                    <div className="refine-field" style={{ maxWidth: 380 }}>
                      <label htmlFor="refine-adr-policy">Optional 1-Page Spec / ADR</label>
                      <select
                        id="refine-adr-policy"
                        className="refine-select"
                        value={adrPolicy}
                        onChange={(e) => setAdrPolicy(e.target.value as ADRPolicyMode)}
                      >
                        <option value="auto">Auto (Draft ADR only if cross-cutting)</option>
                        <option value="adr_pr_first">Always Draft Spec / ADR First</option>
                        <option value="inline_with_stories">Inline Decisions Only (No ADR)</option>
                      </select>
                    </div>
                  )}

                  <div className="refine-footer-bar">
                    <span className="refine-hint">
                      {!isGuidedPath ? (
                        <>
                          Deterministic grounding (<code>0</code> Frontier tokens) → 1 concise
                          drafting call → Review &amp; Publish.
                        </>
                      ) : (
                        <>
                          Starts with deterministic repo grounding, then asks 3–5 sharp Grill Me
                          questions right below.
                        </>
                      )}
                    </span>
                    <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                      {!isGuidedPath ? (
                        <button
                          type="button"
                          id="btn-fast-refine"
                          className="btn btn-primary"
                          disabled={isBusy || (!intakeTitle.trim() && !intakeIssueNum.trim())}
                          onClick={() => void handleFastRefine(false)}
                        >
                          <Zap size={14} />
                          <span>Draft Stories (1-Shot)</span>
                          <ArrowRight size={14} />
                        </button>
                      ) : (
                        <button
                          type="button"
                          id="btn-start-guided"
                          className="btn btn-primary"
                          disabled={isBusy || (!intakeTitle.trim() && !intakeIssueNum.trim())}
                          onClick={() => void handleStartGuidedSpec()}
                        >
                          <Sparkles size={14} />
                          <span>
                            {activeSession?.refinement
                              ? 'Restart Guided Spec'
                              : 'Start Guided Spec (Grill Me)'}
                          </span>
                          <ArrowRight size={14} />
                        </button>
                      )}
                    </div>
                  </div>
                </div>
              </section>

              {/* Inline Guided Spec (Grill Me Q&A or Decision Deck) */}
              {activeSession?.refinement && (
                <section className="panel">
                  {activeSession.refinement.grill?.active ? (
                    <>
                      <div className="panel-header">
                        <div>
                          <h2 className="panel-title">Guided Spec · Grill Me Q&amp;A</h2>
                          <p className="refine-subtitle">
                            Lock the key product &amp; architecture decisions before drafting human
                            Stories.
                          </p>
                        </div>
                        <span className="refine-pill mono">
                          {activeSession.refinement.grill.completed
                            ? `Aligned ✓ (${activeSession.refinement.grill.exchanges.length} settled)`
                            : `Question #${activeSession.refinement.grill.turn_count}`}
                        </span>
                      </div>
                      <div className="panel-body refine-stage-body">
                        <div className="refine-grill-branches">
                          {activeSession.refinement.grill.resolved_branches.map((branch) => (
                            <span key={`res-${branch}`} className="refine-branch-chip resolved">
                              <Check size={11} />
                              <span>{branch}</span>
                            </span>
                          ))}
                          {!activeSession.refinement.grill.completed &&
                            activeSession.refinement.grill.current_branch && (
                              <span className="refine-branch-chip active">
                                <MessageSquare size={11} />
                                <span>{activeSession.refinement.grill.current_branch}</span>
                              </span>
                            )}
                          {activeSession.refinement.grill.remaining_branches.map((branch) => (
                            <span key={`rem-${branch}`} className="refine-branch-chip open">
                              <span>{branch}</span>
                            </span>
                          ))}
                        </div>

                        {activeSession.refinement.grill.exchanges.length > 0 && (
                          <div className="refine-subcard">
                            <div className="refine-subcard-title">
                              <CheckCircle2 size={14} />
                              <span>
                                Locked Decisions ({activeSession.refinement.grill.exchanges.length})
                              </span>
                            </div>
                            <div className="refine-grill-transcript">
                              {activeSession.refinement.grill.exchanges.map((ex) => (
                                <div key={`${ex.turn}-${ex.question.id}`} className="refine-grill-ex">
                                  <div className="refine-grill-ex-head">
                                    <span className="mono refine-muted">Q{ex.turn}</span>
                                    <span className="refine-pill mono">{ex.branch}</span>
                                    <strong style={{ fontSize: 12.5 }}>{ex.question.title}</strong>
                                  </div>
                                  <div className="refine-grill-ex-answer">
                                    <Check size={12} />
                                    <span>{ex.answer_summary}</span>
                                  </div>
                                </div>
                              ))}
                            </div>
                          </div>
                        )}

                        {!activeSession.refinement.grill.completed &&
                          activeSession.refinement.grill.current_question && (
                            <div className="refine-decision-card refine-grill-active-card">
                              <div className="refine-decision-head">
                                <strong>
                                  Question {activeSession.refinement.grill.turn_count} ·{' '}
                                  {activeSession.refinement.grill.current_question.title}
                                </strong>
                                <span className="refine-pill mono">
                                  {activeSession.refinement.grill.current_branch ||
                                    activeSession.refinement.grill.current_question.category}
                                </span>
                              </div>
                              {activeSession.refinement.grill.current_codebase_context && (
                                <div className="refine-grill-codebase">
                                  <strong>Codebase note:</strong>{' '}
                                  <HumanText
                                    text={activeSession.refinement.grill.current_codebase_context}
                                    kind="refinement_prose"
                                    variant="compact"
                                    context="Grill Me codebase context"
                                  />
                                </div>
                              )}
                              <p className="refine-decision-q">
                                {activeSession.refinement.grill.current_question.question}
                              </p>
                              {activeSession.refinement.grill.current_question.why_it_matters && (
                                <p className="refine-muted" style={{ margin: 0 }}>
                                  <strong>Why it matters:</strong>{' '}
                                  {activeSession.refinement.grill.current_question.why_it_matters}
                                </p>
                              )}
                              <div className="refine-options-two">
                                {activeSession.refinement.grill.current_question.options.map(
                                  (opt) => {
                                    const chosen = grillSelectedOption === opt.id
                                    return (
                                      <button
                                        key={opt.id}
                                        type="button"
                                        disabled={isBusy}
                                        className={`refine-option-btn ${chosen ? 'selected' : ''}`}
                                        onClick={() =>
                                          setGrillSelectedOption((prev) =>
                                            prev === opt.id ? '' : opt.id,
                                          )
                                        }
                                      >
                                        <div className="refine-option-top">
                                          <span>
                                            {opt.recommended ? '★ (Recommended) ' : ''}
                                            {opt.label}
                                          </span>
                                          {chosen && <Check size={14} />}
                                        </div>
                                        {opt.pros.length > 0 && (
                                          <div className="refine-pros">+ {opt.pros.join(' · ')}</div>
                                        )}
                                        {opt.cons.length > 0 && (
                                          <div className="refine-cons">− {opt.cons.join(' · ')}</div>
                                        )}
                                      </button>
                                    )
                                  },
                                )}
                              </div>
                              <textarea
                                id="refine-grill-custom-answer"
                                rows={2}
                                className="refine-textarea"
                                disabled={isBusy}
                                placeholder="Optional: add nuance or write your own answer..."
                                value={grillCustomAnswer}
                                onChange={(e) => setGrillCustomAnswer(e.target.value)}
                              />
                              <div className="refine-footer-bar" style={{ marginTop: 4 }}>
                                <button
                                  type="button"
                                  id="btn-grill-wrap-up"
                                  className="btn"
                                  disabled={isBusy}
                                  onClick={() => void handleAnswerGrill(true)}
                                >
                                  <span>Wrap Up &amp; Lock Decisions</span>
                                </button>
                                <button
                                  type="button"
                                  id="btn-grill-next"
                                  className="btn btn-primary"
                                  disabled={
                                    isBusy || (!grillSelectedOption && !grillCustomAnswer.trim())
                                  }
                                  onClick={() => void handleAnswerGrill(false)}
                                >
                                  <span>Answer &amp; Next Question</span>
                                  <ArrowRight size={14} />
                                </button>
                              </div>
                            </div>
                          )}

                        {activeSession.refinement.grill.completed && (
                          <>
                            <div className="refine-subcard refine-grill-summary-card">
                              <div className="refine-subcard-title">
                                <CheckCircle2 size={14} />
                                <span>
                                  Shared Understanding Summary
                                  {activeSession.refinement.grill.wrapped_up_early
                                    ? ' (Wrapped Up Early)'
                                    : ''}
                                </span>
                              </div>
                              {activeSession.refinement.grill.shared_understanding_summary ? (() => {
                                const grillSummaryText =
                                  activeSession.refinement.grill.shared_understanding_summary
                                return (
                                  <HumanText
                                    text={grillSummaryText}
                                    kind="refinement_prose"
                                    context="Grill Me shared understanding summary"
                                    rawRenderer={() => (
                                      <p className="refine-grill-summary-text">
                                        {grillSummaryText}
                                      </p>
                                    )}
                                  />
                                )
                              })() : (
                                <p className="refine-grill-summary-text">
                                  All key decisions settled and ready to draft Stories.
                                </p>
                              )}
                              {activeSession.refinement.inline_technical_decisions.length > 0 && (
                                <ul className="refine-bullet-list" style={{ marginTop: 6 }}>
                                  {activeSession.refinement.inline_technical_decisions.map(
                                    (inv) => (
                                      <li key={inv}>{inv}</li>
                                    ),
                                  )}
                                </ul>
                              )}
                            </div>

                            <div className="refine-inline-prompt">
                              <input
                                type="text"
                                className="refine-input"
                                disabled={isBusy}
                                placeholder="Optional: probe one more angle before drafting..."
                                value={grillFollowUpTopic}
                                onChange={(e) => setGrillFollowUpTopic(e.target.value)}
                              />
                              <button
                                type="button"
                                className="btn btn-sm"
                                disabled={isBusy || !grillFollowUpTopic.trim()}
                                onClick={() => void handleGrillFollowUp()}
                              >
                                <MessageSquare size={12} />
                                <span>Ask Follow-Up</span>
                              </button>
                            </div>

                            {activeSession.refinement.adr_proposal.required && (
                              <div className="refine-subcard">
                                <div className="refine-collision-head">
                                  <div>
                                    <div className="refine-subcard-title">
                                      <AlertTriangle size={14} />
                                      <span>Optional 1-Page Spec / ADR</span>
                                    </div>
                                    <div className="mono refine-muted">
                                      {activeSession.refinement.adr_proposal.path}
                                    </div>
                                  </div>
                                  <div style={{ display: 'flex', gap: 6 }}>
                                    <button
                                      type="button"
                                      className={`btn btn-sm ${adrMode === 'adr_pr_first' ? 'btn-primary' : ''}`}
                                      onClick={() => setAdrMode('adr_pr_first')}
                                    >
                                      Spec/ADR PR First
                                    </button>
                                    <button
                                      type="button"
                                      className={`btn btn-sm ${adrMode === 'inline_with_stories' ? 'btn-primary' : ''}`}
                                      onClick={() => setAdrMode('inline_with_stories')}
                                    >
                                      Inline With Stories
                                    </button>
                                  </div>
                                </div>
                                <textarea
                                  rows={6}
                                  className="refine-textarea mono"
                                  value={adrMarkdown}
                                  onChange={(e) => setAdrMarkdown(e.target.value)}
                                />
                              </div>
                            )}

                            <div className="refine-footer-bar">
                              <span className="refine-hint">
                                Drafts concise human-sized Stories with deterministic checks.
                              </span>
                              <button
                                type="button"
                                id="btn-lock-and-slice"
                                className="btn btn-primary"
                                disabled={isBusy}
                                onClick={() => void handleLockDecisionsAndSlice()}
                              >
                                <Layers size={14} />
                                <span>Draft Stories</span>
                                <ArrowRight size={14} />
                              </button>
                            </div>
                          </>
                        )}
                      </div>
                    </>
                  ) : (
                    <>
                      <div className="panel-header">
                        <div>
                          <h2 className="panel-title">Guided Spec · Decisions</h2>
                          <p className="refine-subtitle">
                            Confirm the open decisions below, then draft your human Stories.
                          </p>
                        </div>
                        <span className="refine-pill mono">
                          {activeSession.refinement.decision_cards.length} Decision(s)
                        </span>
                      </div>
                      <div className="panel-body refine-stage-body">
                        {activeSession.refinement.decision_cards.map((card, idx) => (
                          <div key={card.id} className="refine-decision-card">
                            <div className="refine-decision-head">
                              <strong>
                                {idx + 1}. {card.title}
                              </strong>
                              <span className="refine-pill mono">{card.category}</span>
                            </div>
                            <p className="refine-decision-q">{card.question}</p>
                            <div className="refine-options-two">
                              {card.options.map((opt) => {
                                const chosen = decisionSelections[card.id] === opt.id
                                return (
                                  <button
                                    key={opt.id}
                                    type="button"
                                    className={`refine-option-btn ${chosen ? 'selected' : ''}`}
                                    onClick={() =>
                                      setDecisionSelections((prev) => ({
                                        ...prev,
                                        [card.id]: opt.id,
                                      }))
                                    }
                                  >
                                    <div className="refine-option-top">
                                      <span>
                                        {opt.recommended ? '★ ' : ''}
                                        {opt.label}
                                      </span>
                                      {chosen && <Check size={14} />}
                                    </div>
                                    {opt.pros.length > 0 && (
                                      <div className="refine-pros">+ {opt.pros.join(' · ')}</div>
                                    )}
                                    {opt.cons.length > 0 && (
                                      <div className="refine-cons">− {opt.cons.join(' · ')}</div>
                                    )}
                                  </button>
                                )
                              })}
                            </div>
                            <input
                              type="text"
                              className="refine-input"
                              placeholder="Optional custom note..."
                              value={customAnswers[card.id] ?? ''}
                              onChange={(e) =>
                                setCustomAnswers((prev) => ({ ...prev, [card.id]: e.target.value }))
                              }
                            />
                          </div>
                        ))}

                        {activeSession.refinement.adr_proposal.required && (
                          <div className="refine-subcard">
                            <div className="refine-collision-head">
                              <div>
                                <div className="refine-subcard-title">
                                  <AlertTriangle size={14} />
                                  <span>Optional 1-Page Spec / ADR</span>
                                </div>
                                <div className="mono refine-muted">
                                  {activeSession.refinement.adr_proposal.path}
                                </div>
                              </div>
                              <div style={{ display: 'flex', gap: 6 }}>
                                <button
                                  type="button"
                                  className={`btn btn-sm ${adrMode === 'adr_pr_first' ? 'btn-primary' : ''}`}
                                  onClick={() => setAdrMode('adr_pr_first')}
                                >
                                  Spec/ADR PR First
                                </button>
                                <button
                                  type="button"
                                  className={`btn btn-sm ${adrMode === 'inline_with_stories' ? 'btn-primary' : ''}`}
                                  onClick={() => setAdrMode('inline_with_stories')}
                                >
                                  Inline With Stories
                                </button>
                              </div>
                            </div>
                            <textarea
                              rows={6}
                              className="refine-textarea mono"
                              value={adrMarkdown}
                              onChange={(e) => setAdrMarkdown(e.target.value)}
                            />
                          </div>
                        )}

                        <div className="refine-footer-bar">
                          <span className="refine-hint">
                            Drafts concise human-sized Stories with deterministic checks.
                          </span>
                          <button
                            type="button"
                            id="btn-lock-and-slice"
                            className="btn btn-primary"
                            disabled={isBusy}
                            onClick={() => void handleLockDecisionsAndSlice()}
                          >
                            <Layers size={14} />
                            <span>Draft Stories</span>
                            <ArrowRight size={14} />
                          </button>
                        </div>
                      </div>
                    </>
                  )}
                </section>
              )}
            </div>
          )}

          {/* STEP 2: REVIEW DRAFT (Stories + Dependency DAG + Deterministic Health Badge + Inline Edit) */}
          {activeStep === 2 && !showStageProgressView && activeSession?.draft && (
            <div className="refine-stage-body">
              {/* Compact Deterministic Health Strip */}
              <div className="refine-health-strip panel">
                <div className="panel-body" style={{ padding: '10px 14px', display: 'flex', flexDirection: 'column', gap: 8 }}>
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                      {dorFails > 0 ? (
                        <span className="refine-pill error mono">
                          <AlertTriangle size={12} />
                          <span>{dorFails} Check Failure(s)</span>
                        </span>
                      ) : dorWarns > 0 ? (
                        <span className="refine-pill warn mono">
                          <CheckCircle2 size={12} />
                          <span>Ready · {dorWarns} Note(s)</span>
                        </span>
                      ) : (
                        <span className="refine-pill ok mono">
                          <CheckCircle2 size={12} />
                          <span>Structural Checks Passed</span>
                        </span>
                      )}
                      <span className="refine-muted" style={{ fontSize: 12.5 }}>
                        {activeSession.draft.stories.length}{' '}
                        {activeSession.draft.stories.length === 1 ? 'Story' : 'Stories'} · Acyclic
                        DAG · Non-empty ACs · 0 Frontier audit tokens
                      </span>
                    </div>
                    <button
                      type="button"
                      id="btn-goto-publish"
                      className="btn btn-sm btn-primary"
                      disabled={isBusy}
                      onClick={() => setActiveStep(3)}
                    >
                      <span>Continue to Publish</span>
                      <ArrowRight size={13} />
                    </button>
                  </div>

                  {healthIssues.length > 0 && (
                    <div className="refine-health-issues">
                      {healthIssues.map((item, idx) => (
                        <div key={`${item.storyKey}-${idx}`} className="refine-health-issue-row">
                          <span className={`refine-sev-pill st-${item.status}`}>{item.status}</span>
                          <span className="mono" style={{ fontWeight: 600 }}>
                            {item.storyKey}
                          </span>
                          <span>{item.evidence}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>

              {/* Dependency Graph Preview */}
              <section className="panel">
                <div className="panel-header">
                  <div>
                    <h2 className="panel-title">2. Review Draft · {activeSession.draft.epic.title}</h2>
                    <p className="refine-subtitle">
                      Click any story node below to inspect, edit inline, remove, or adjust before
                      publishing.
                    </p>
                  </div>
                  <span className="refine-pill mono">
                    {activeSession.draft.stories.length}{' '}
                    {activeSession.draft.stories.length === 1 ? 'Story' : 'Stories'}
                  </span>
                </div>
                <div className="panel-body">
                  <div className="refine-dag-wrap">
                    <svg
                      viewBox={`0 0 ${dagLayout.svgW} ${dagLayout.svgH}`}
                      className="refine-dag-svg"
                      role="img"
                      aria-label="Draft Story Dependency DAG"
                    >
                      <defs>
                        <marker
                          id="refine-arrow"
                          viewBox="0 0 10 10"
                          refX="9"
                          refY="5"
                          markerWidth="6"
                          markerHeight="6"
                          orient="auto-start-reverse"
                        >
                          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--text-muted)" />
                        </marker>
                      </defs>
                      {dagLayout.waveNums.map((w, idx) => (
                        <text
                          key={w}
                          x={20 + idx * dagLayout.colW}
                          y={18}
                          fontSize="12"
                          fontWeight="600"
                          fill="var(--text-muted)"
                        >
                          Wave {w}
                          {(dagLayout.waves.get(w)?.length ?? 0) > 1 ? ' (Parallel)' : ''}
                        </text>
                      ))}
                      {dagLayout.stories.flatMap((st) =>
                        st.depends_on_keys.map((dk) => {
                          const from = dagLayout.nodePos.get(dk)
                          const to = dagLayout.nodePos.get(st.key)
                          if (!from || !to) return null
                          const x1 = from.x + from.w
                          const y1 = from.y + from.h / 2
                          const x2 = to.x
                          const y2 = to.y + to.h / 2
                          const cx = (x1 + x2) / 2
                          return (
                            <path
                              key={`${dk}-${st.key}`}
                              d={`M ${x1} ${y1} C ${cx} ${y1}, ${cx} ${y2}, ${x2} ${y2}`}
                              fill="none"
                              stroke="var(--text-muted)"
                              strokeWidth="1.6"
                              markerEnd="url(#refine-arrow)"
                            />
                          )
                        }),
                      )}
                      {dagLayout.stories.map((st) => {
                        const pos = dagLayout.nodePos.get(st.key)
                        if (!pos) return null
                        const isSel = selectedStory?.key === st.key
                        const dorItem = activeSession.dor_report?.stories.find(
                          (x) => x.story_key === st.key,
                        )
                        const hasDorWarn = dorItem?.gates.some((g) => g.status === 'warn') ?? false
                        const dotFill =
                          dorItem && !dorItem.passed
                            ? 'var(--tone-crimson-fg)'
                            : hasDorWarn
                              ? 'var(--tone-amber-fg)'
                              : 'var(--tone-emerald-fg)'
                        const shortTitle = st.title
                          .replace(/^\[Story\]\s*/i, '')
                          .slice(0, 22)
                        return (
                          <g
                            key={st.key}
                            className="refine-dag-node"
                            onClick={() => {
                              setSelectedStoryKey(st.key)
                              setEditingStoryKey(null)
                            }}
                          >
                            <rect
                              x={pos.x}
                              y={pos.y}
                              width={pos.w}
                              height={pos.h}
                              rx="9"
                              fill="var(--bg-surface)"
                              stroke={isSel ? 'var(--border-focus)' : 'var(--border-strong)'}
                              strokeWidth={isSel ? '2.2' : '1.2'}
                            />
                            <circle cx={pos.x + 14} cy={pos.y + 18} r="4.5" fill={dotFill} />
                            <text
                              x={pos.x + 25}
                              y={pos.y + 22}
                              fontSize="12"
                              fontWeight="700"
                              fill="var(--text-primary)"
                            >
                              {st.key} · {st.priority}
                            </text>
                            <text
                              x={pos.x + pos.w - 10}
                              y={pos.y + 22}
                              fontSize="11"
                              textAnchor="end"
                              fill="var(--text-muted)"
                            >
                              {st.reserved_sequence}
                            </text>
                            <text
                              x={pos.x + 12}
                              y={pos.y + 42}
                              fontSize="12"
                              fill="var(--text-primary)"
                            >
                              {shortTitle}
                            </text>
                            <text
                              x={pos.x + 12}
                              y={pos.y + 58}
                              fontSize="11"
                              fill="var(--text-muted)"
                            >
                              {st.layer}
                            </text>
                          </g>
                        )
                      })}
                    </svg>
                  </div>
                </div>
              </section>

              {/* Selected Story Inspector & Inline Editor */}
              {selectedStory && (
                <section className="panel">
                  <div className="panel-header">
                    <div>
                      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginBottom: 4 }}>
                        <span className="refine-pill mono strong">{selectedStory.key}</span>
                        <span className="refine-pill mono">{selectedStory.priority}</span>
                        {selectedStory.estimated_scope && (
                          <span className="refine-pill mono">{selectedStory.estimated_scope}</span>
                        )}
                      </div>
                      <h3 className="panel-title">{selectedStory.title}</h3>
                    </div>
                    <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                      {editingStoryKey === selectedStory.key ? (
                        <>
                          <button
                            type="button"
                            className="btn btn-sm btn-primary"
                            disabled={isBusy}
                            onClick={() => void handleSaveStoryEdits()}
                          >
                            <Check size={12} />
                            <span>Save</span>
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={() => setEditingStoryKey(null)}
                          >
                            Cancel
                          </button>
                        </>
                      ) : (
                        <>
                          <button
                            type="button"
                            id="btn-edit-story-inline"
                            className="btn btn-sm"
                            disabled={isBusy}
                            onClick={() => handleStartEditStory(selectedStory)}
                          >
                            <Pencil size={12} />
                            <span>Edit</span>
                          </button>
                          {activeSession.draft.stories.length > 1 && (
                            <button
                              type="button"
                              id="btn-remove-story-inline"
                              className="btn btn-sm btn-ghost"
                              disabled={isBusy}
                              title="Remove story from draft"
                              onClick={() => void handleRemoveStoryInline(selectedStory.key)}
                            >
                              <Trash2 size={12} />
                              <span>Remove</span>
                            </button>
                          )}
                          <button
                            type="button"
                            className={`btn btn-sm ${storyViewMode === 'structured' ? 'btn-primary' : ''}`}
                            onClick={() => setStoryViewMode('structured')}
                          >
                            Structured
                          </button>
                          <button
                            type="button"
                            className={`btn btn-sm ${storyViewMode === 'markdown' ? 'btn-primary' : ''}`}
                            onClick={() => setStoryViewMode('markdown')}
                          >
                            <Code2 size={13} />
                            <span>Markdown</span>
                          </button>
                        </>
                      )}
                    </div>
                  </div>
                  <div className="panel-body refine-stage-body">
                    {editingStoryKey === selectedStory.key ? (
                      <div className="refine-form">
                        <div className="refine-field">
                          <label htmlFor="edit-story-title">Story Title</label>
                          <input
                            id="edit-story-title"
                            type="text"
                            className="refine-input"
                            value={editStoryTitle}
                            onChange={(e) => setEditStoryTitle(e.target.value)}
                          />
                        </div>
                        <div className="refine-field">
                          <label htmlFor="edit-story-goal">Goal</label>
                          <textarea
                            id="edit-story-goal"
                            rows={2}
                            className="refine-textarea"
                            value={editStoryGoal}
                            onChange={(e) => setEditStoryGoal(e.target.value)}
                          />
                        </div>
                        <div className="refine-field">
                          <label htmlFor="edit-story-contract">Behavioral / Wire Contract</label>
                          <textarea
                            id="edit-story-contract"
                            rows={3}
                            className="refine-textarea mono"
                            value={editStoryContract}
                            onChange={(e) => setEditStoryContract(e.target.value)}
                          />
                        </div>
                        <div className="refine-field">
                          <label htmlFor="edit-story-acs">Acceptance Criteria (one per line)</label>
                          <textarea
                            id="edit-story-acs"
                            rows={4}
                            className="refine-textarea"
                            value={editStoryAcs}
                            onChange={(e) => setEditStoryAcs(e.target.value)}
                          />
                        </div>
                      </div>
                    ) : (
                      <>
                        {/* Lightweight AI Adjustment Strip */}
                        <div className="refine-action-strip">
                          <div className="refine-inline-prompt" style={{ flex: 1 }}>
                            <input
                              type="text"
                              className="refine-input"
                              placeholder="Ask AI to adjust this story (e.g. tighten scope, add OAuth retry AC)..."
                              value={customRefinePrompt}
                              onChange={(e) => setCustomRefinePrompt(e.target.value)}
                            />
                            <button
                              type="button"
                              className="btn btn-sm"
                              disabled={isBusy || !customRefinePrompt.trim()}
                              onClick={() => void handleSurgicalRefine('custom', customRefinePrompt)}
                            >
                              <Sparkles size={12} />
                              <span>Adjust</span>
                            </button>
                          </div>
                        </div>

                        <div className="refine-subcard">
                          {(() => {
                            const storyMd = renderStoryPreviewMarkdown(
                              selectedStory,
                              activeSession.draft.epic.title,
                            )
                            return (
                              <HumanText
                                text={storyMd}
                                kind="refinement_story"
                                context={`Draft story: ${selectedStory.title}`}
                                rawLabel={
                                  storyViewMode === 'markdown'
                                    ? 'Show raw markdown'
                                    : 'Show full spec details'
                                }
                                rawRenderer={() =>
                                  storyViewMode === 'markdown' ? (
                                    <pre className="refine-code-block mono">{storyMd}</pre>
                                  ) : (
                                <div className="refine-two-col">
                                  <div className="refine-stage-body">
                                    <div className="refine-subcard">
                                      <div className="refine-subcard-title">Goal</div>
                                      <p style={{ margin: 0, fontSize: 13 }}>
                                        {selectedStory.problem_goal}
                                      </p>
                                    </div>
                                    <div className="refine-subcard">
                                      <div className="refine-subcard-title">Target Modules</div>
                                      <div className="refine-chip-wrap">
                                        {selectedStory.target_modules.map((m) => (
                                          <span key={m} className="refine-pill mono">
                                            {m}
                                          </span>
                                        ))}
                                      </div>
                                    </div>
                                    <div className="refine-subcard">
                                      <div className="refine-subcard-title">
                                        Behavioral / Wire Contract
                                      </div>
                                      <p className="mono" style={{ margin: 0, fontSize: 12 }}>
                                        {selectedStory.contract_spec}
                                      </p>
                                    </div>
                                    <div className="refine-subcard">
                                      <div className="refine-subcard-title">Key Invariants</div>
                                      <ul className="refine-ul">
                                        {selectedStory.invariants.map((inv, i) => (
                                          <li key={i}>{inv}</li>
                                        ))}
                                      </ul>
                                    </div>
                                  </div>

                                  <div className="refine-stage-body">
                                    <div className="refine-subcard">
                                      <div
                                        className="refine-subcard-title"
                                        style={{ color: 'var(--tone-emerald-fg)' }}
                                      >
                                        Acceptance Criteria &amp; Verification
                                      </div>
                                      <ul className="refine-ul">
                                        {selectedStory.acceptance_criteria.map((ac, i) => (
                                          <li key={i}>{ac}</li>
                                        ))}
                                      </ul>
                                    </div>

                                    <div className="refine-subcard">
                                      <div
                                        className="refine-subcard-title"
                                        style={{ color: 'var(--tone-amber-fg)' }}
                                      >
                                        Edge Cases ({selectedStory.adversarial_edge_cases.length})
                                      </div>
                                      <ul className="refine-ul">
                                        {selectedStory.adversarial_edge_cases.map((c, i) => (
                                          <li key={i}>{c}</li>
                                        ))}
                                      </ul>
                                      <div style={{ display: 'flex', gap: 6, marginTop: 6 }}>
                                        <input
                                          type="text"
                                          className="refine-input"
                                          placeholder="Add edge case..."
                                          value={newEdgeCaseText}
                                          onChange={(e) => setNewEdgeCaseText(e.target.value)}
                                        />
                                        <button
                                          type="button"
                                          className="btn btn-sm"
                                          disabled={isBusy || !newEdgeCaseText.trim()}
                                          onClick={() => void handleAddEdgeCaseInline()}
                                        >
                                          Add
                                        </button>
                                      </div>
                                    </div>

                                    {(selectedStory.non_goals.length > 0 ||
                                      selectedStory.frozen_boundaries.length > 0) && (
                                      <div className="refine-subcard">
                                        <div
                                          className="refine-subcard-title"
                                          style={{ color: 'var(--tone-crimson-fg)' }}
                                        >
                                          <Lock size={13} />
                                          <span>Non-Goals &amp; Frozen Boundaries</span>
                                        </div>
                                        {selectedStory.non_goals.length > 0 && (
                                          <div className="refine-muted" style={{ fontSize: 12 }}>
                                            Out of scope: {selectedStory.non_goals.join(' · ')}
                                          </div>
                                        )}
                                        <div className="refine-chip-wrap">
                                          {selectedStory.frozen_boundaries.map((fb) => (
                                            <span key={fb} className="refine-frozen-chip mono">
                                              <ShieldAlert size={11} />
                                              {fb}
                                            </span>
                                          ))}
                                        </div>
                                      </div>
                                    )}
                                  </div>
                                </div>
                              )
                            }
                              />
                            )
                          })()}
                        </div>
                      </>
                    )}

                    <div className="refine-footer-bar">
                      <button type="button" className="btn" onClick={() => setActiveStep(1)}>
                        ← Back to Describe
                      </button>
                      <button
                        type="button"
                        className="btn btn-primary"
                        disabled={isBusy}
                        onClick={() => setActiveStep(3)}
                      >
                        <span>Continue to Publish</span>
                        <ArrowRight size={14} />
                      </button>
                    </div>
                  </div>
                </section>
              )}
            </div>
          )}

          {/* STEP 3: PUBLISH */}
          {activeStep === 3 && !showStageProgressView && activeSession?.draft && (
            <section className="panel">
              <div className="panel-header">
                <div>
                  <h2 className="panel-title">3. Publish to GitHub</h2>
                  <p className="refine-subtitle">
                    Creates Stories in dependency order with wired <code>depends_on: [#N]</code>{' '}
                    links and queues them for VibeFab.
                  </p>
                </div>
                {activeSession.publish_result && (
                  <span className="refine-pill ok mono">
                    <CheckCircle2 size={13} />
                    <span>Published</span>
                  </span>
                )}
              </div>

              <div className="panel-body refine-stage-body">
                {dorFails > 0 && !activeSession.publish_result && (
                  <div className="alert-banner urgent">
                    <span>
                      <strong>Structural Check Failed:</strong> {dorFails} issue(s) block publishing
                      directly to <code>status:ready</code>. Edit the story in Step 2 or park in{' '}
                      <code>status:backlog</code>.
                    </span>
                    <button type="button" className="btn btn-sm" onClick={() => setActiveStep(2)}>
                      Back to Review Draft
                    </button>
                  </div>
                )}

                {!activeSession.publish_result ? (
                  <>
                    <div className="refine-subcard">
                      <div className="refine-collision-head">
                        <div>
                          <strong>Initial Queue Label</strong>
                          <div className="refine-muted">
                            <code>status:ready</code> queues Wave 1 immediately for{' '}
                            <code>vibefab daemon</code>.
                          </div>
                        </div>
                        <div style={{ display: 'flex', gap: 6 }}>
                          <button
                            type="button"
                            className={`btn btn-sm mono ${queueLabel === 'status:ready' ? 'btn-primary' : ''}`}
                            onClick={() => setQueueLabel('status:ready')}
                          >
                            status:ready
                          </button>
                          <button
                            type="button"
                            className={`btn btn-sm mono ${queueLabel === 'status:backlog' ? 'btn-primary' : ''}`}
                            onClick={() => setQueueLabel('status:backlog')}
                          >
                            status:backlog
                          </button>
                        </div>
                      </div>
                    </div>

                    {dryRunPlan && (
                      <div className="refine-subcard">
                        <div className="refine-subcard-title">
                          <GitBranch size={14} />
                          <span>Publish Preview (Dry Run)</span>
                        </div>
                        <ol className="refine-mutation-list mono">
                          {dryRunPlan.mutations.map((m) => (
                            <li key={m.order}>
                              <strong>{m.label}</strong>
                              {m.detail ? <span className="refine-muted"> — {m.detail}</span> : null}
                            </li>
                          ))}
                        </ol>
                      </div>
                    )}

                    <div className="refine-footer-bar">
                      <button type="button" className="btn" onClick={() => setActiveStep(2)}>
                        ← Back to Review Draft
                      </button>
                      <button
                        type="button"
                        id="btn-publish-github"
                        className="btn btn-primary"
                        disabled={isBusy || (dorFails > 0 && queueLabel === 'status:ready')}
                        onClick={() => void handlePublish()}
                      >
                        <Send size={14} />
                        <span>
                          Publish{' '}
                          {activeSession.draft.stories.length +
                            (activeSession.draft.epic.create_epic ? 1 : 0)}{' '}
                          {activeSession.draft.stories.length +
                            (activeSession.draft.epic.create_epic ? 1 : 0) ===
                          1
                            ? 'Issue'
                            : 'Issues'}{' '}
                          to GitHub
                        </span>
                      </button>
                    </div>
                  </>
                ) : (
                  <div className="refine-stage-body">
                    <div className="refine-subcard">
                      <div
                        className="refine-subcard-title"
                        style={{ color: 'var(--tone-emerald-fg)' }}
                      >
                        <CheckCircle2 size={15} />
                        <span>Published to {activeSession.repo_full_name}</span>
                      </div>
                      {activeSession.publish_result.adr_pr_url && (
                        <div className="mono" style={{ fontSize: 12 }}>
                          Spec / ADR PR:{' '}
                          <a
                            href={activeSession.publish_result.adr_pr_url}
                            target="_blank"
                            rel="noreferrer"
                          >
                            PR #{activeSession.publish_result.adr_pr_number}
                          </a>
                        </div>
                      )}
                      {activeSession.publish_result.epic_issue && (
                        <div className="mono" style={{ fontSize: 13 }}>
                          <strong>Epic #{activeSession.publish_result.epic_issue.number}:</strong>{' '}
                          {activeSession.publish_result.epic_issue.title} (
                          {activeSession.publish_result.sub_issues_linked} native sub-issue(s)
                          linked)
                        </div>
                      )}
                      {activeSession.publish_result.linked_audit_id && (
                        <div
                          className="mono"
                          style={{
                            fontSize: 12,
                            display: 'flex',
                            alignItems: 'center',
                            gap: 6,
                            flexWrap: 'wrap',
                          }}
                        >
                          <span>
                            Audit{' '}
                            <strong>{activeSession.publish_result.linked_audit_id}</strong>
                            {activeSession.publish_result.linked_audit_finding_ids?.length
                              ? ` (${activeSession.publish_result.linked_audit_finding_ids.join(', ')})`
                              : ''}
                          </span>
                          <span className="badge badge-amber">Pending Fix</span>
                        </div>
                      )}
                      <div className="refine-list">
                        {activeSession.publish_result.story_issues.map((si) => {
                          const publishedToBacklog =
                            activeSession.publish_result?.queue_label === 'status:backlog'
                          return (
                            <div key={si.number} className="refine-collision-head">
                              <span className="mono" style={{ fontSize: 12 }}>
                                <strong>#{si.number}</strong> [{si.key}] {si.title}
                              </span>
                              {publishedToBacklog ? (
                                <span
                                  className="badge badge-slate mono"
                                  title="Parked in backlog — mark ready on the Issue Board before running"
                                >
                                  status:backlog
                                </span>
                              ) : (
                                onRunIssue && (
                                  <button
                                    type="button"
                                    className="btn btn-sm"
                                    onClick={() => onRunIssue(si.number, false)}
                                  >
                                    <Play size={11} />
                                    <span>Run Now</span>
                                  </button>
                                )
                              )}
                            </div>
                          )
                        })}
                      </div>
                    </div>

                    <div className="refine-footer-bar">
                      <button type="button" className="btn" onClick={handleNewDraft}>
                        <Plus size={13} />
                        <span>Draft Another Story</span>
                      </button>
                      <button type="button" className="btn btn-primary" onClick={onNavigateBoard}>
                        <span>Open Board</span>
                        <ChevronRight size={14} />
                      </button>
                    </div>
                  </div>
                )}
              </div>
            </section>
          )}
          </div>
        </div>
      </div>

      {/* Right-Edge Resizable Dock for Saved Drafts & Activity Stream */}
      <EdgeDock<RefineDockTab>
        ariaLabel="Intake studio drawers"
        storageKey="vf-refine-dock-width"
        defaultWidth={380}
        minWidth={300}
        maxWidth={720}
        tabs={dockTabs}
        activeTab={activeDock}
        onActiveTabChange={setActiveDock}
      />

      {/* Lessons Harvester Modal */}
      {lessonsOpen && (
        <div
          className="modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-labelledby="lessons-modal-title"
          onClick={(e) => {
            if (e.target === e.currentTarget) setLessonsOpen(false)
          }}
        >
          <div className="modal-panel lessons-modal-panel" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <div style={{ minWidth: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <BookOpen size={17} />
                  <h2 id="lessons-modal-title" className="panel-title">
                    Harvested Lessons
                  </h2>
                  {pendingLessonsCount > 0 && (
                    <span className="badge badge-amber">{pendingLessonsCount} pending</span>
                  )}
                </div>
                <p className="modal-subtitle">
                  Promote recurring Merge gate and review findings into standing repository
                  invariants.
                </p>
              </div>
              <button
                id="btn-close-lessons-header"
                type="button"
                className="btn btn-sm modal-close-btn"
                onClick={() => setLessonsOpen(false)}
                aria-label="Close lessons"
                title="Close (Esc)"
              >
                <X size={15} />
                <span>Close</span>
              </button>
            </div>

            <div className="modal-body">
              {lessonError && (
                <div className="alert-banner error" role="alert">
                  <span>{lessonError}</span>
                </div>
              )}
              {lessonNotice && (
                <div className="alert-banner info" role="status">
                  <span>{lessonNotice}</span>
                </div>
              )}

              <div className="lessons-toolbar">
                <div className="lessons-filter-group" role="group" aria-label="Filter lessons by status">
                  {(
                    [
                      ['all', `All (${lessonCounts.all})`],
                      ['pending', `Pending (${lessonCounts.pending})`],
                      ['promoted', `Promoted (${lessonCounts.promoted})`],
                      ['dismissed', `Dismissed (${lessonCounts.dismissed})`],
                    ] as const
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      id={`btn-lessons-filter-${key}`}
                      type="button"
                      className={`btn btn-sm ${lessonFilter === key ? 'btn-primary' : ''}`}
                      onClick={() => setLessonFilter(key)}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                <button
                  id="btn-scan-recent-runs"
                  type="button"
                  className="btn btn-sm"
                  disabled={harvestingLessons || globalBusyLabel !== null}
                  onClick={() => void handleHarvestLessons()}
                >
                  {harvestingLessons ? (
                    <Loader2 size={13} className="spin" />
                  ) : (
                    <RefreshCw size={13} />
                  )}
                  <span>{harvestingLessons ? 'Scanning runs…' : 'Scan Recent Runs'}</span>
                </button>
              </div>

              {visibleLessons.length === 0 ? (
                <div className="lessons-empty">
                  <div className="lessons-empty-icon">
                    <BookOpen size={18} />
                  </div>
                  <p className="lessons-empty-title">
                    {lessons.length === 0
                      ? 'No recurring defect lessons detected yet'
                      : `No ${lessonFilter} lessons`}
                  </p>
                  <p className="lessons-empty-desc">
                    {lessons.length === 0
                      ? 'Scan recent factory runs to harvest recurring Merge gate rejections, review findings, and needs-human escalations into reusable invariants.'
                      : 'Switch filters to inspect lessons in other states, or scan recent runs for newly harvested findings.'}
                  </p>
                  <div style={{ display: 'flex', gap: 8, marginTop: 4, flexWrap: 'wrap', justifyContent: 'center' }}>
                    {lessons.length === 0 ? (
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        disabled={harvestingLessons || globalBusyLabel !== null}
                        onClick={() => void handleHarvestLessons()}
                      >
                        {harvestingLessons ? (
                          <Loader2 size={13} className="spin" />
                        ) : (
                          <RefreshCw size={13} />
                        )}
                        <span>{harvestingLessons ? 'Scanning runs…' : 'Scan Recent Runs'}</span>
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => setLessonFilter('all')}
                      >
                        Show all lessons ({lessons.length})
                      </button>
                    )}
                  </div>
                </div>
              ) : (
                <div className="lessons-list">
                  {visibleLessons.map((les) => {
                    const acting = lessonActionId === les.id
                    const statusBadgeClass =
                      les.status === 'promoted'
                        ? 'badge-emerald'
                        : les.status === 'pending'
                          ? 'badge-amber'
                          : 'badge-slate'
                    const statusLabel =
                      les.status === 'promoted'
                        ? 'Promoted'
                        : les.status === 'pending'
                          ? 'Pending review'
                          : 'Dismissed'
                    return (
                      <div key={les.id} className={`lesson-card is-${les.status}`}>
                        <div className="lesson-card-top">
                          <div className="lesson-card-badges">
                            <span className={`badge ${statusBadgeClass}`}>{statusLabel}</span>
                            <span className="badge badge-slate mono">
                              {les.occurrences}× {les.occurrences === 1 ? 'run' : 'runs'}
                            </span>
                            {les.promoted_target && (
                              <span className="badge badge-teal mono">{les.promoted_target}</span>
                            )}
                          </div>
                          {les.created_at && (
                            <span
                              className="mono"
                              style={{ fontSize: 11.5, color: 'var(--text-muted)' }}
                            >
                              {formatRelativeTime(les.created_at)}
                            </span>
                          )}
                        </div>

                        <h3 className="lesson-card-title">{les.title}</h3>

                        <div className="lesson-rule-box">
                          <span className="lesson-rule-label">
                            {les.status === 'promoted' ? 'Standing Rule' : 'Proposed Rule'}
                          </span>
                          <HumanText
                            text={[les.rule_text, les.evidence_summary].filter(Boolean).join('\n\n')}
                            kind="refinement_prose"
                            context={`Lesson: ${les.title}`}
                            rawLabel="Show full rule & evidence"
                            rawRenderer={() => (
                              <>
                                <p className="lesson-rule-text">{les.rule_text}</p>
                                {les.evidence_summary && (
                                  <div className="lesson-evidence" style={{ marginTop: 6 }}>
                                    {les.evidence_summary}
                                  </div>
                                )}
                              </>
                            )}
                          />
                        </div>

                        {les.applies_to_globs && les.applies_to_globs.length > 0 && (
                          <div className="lesson-globs">
                            <span style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                              Scope:
                            </span>
                            {les.applies_to_globs.map((glob) => (
                              <span key={glob} className="refine-pill mono">
                                {glob}
                              </span>
                            ))}
                          </div>
                        )}

                        {les.adversarial_test_template && (
                          <details className="lesson-test-details">
                            <summary>Security / edge-case test template</summary>
                            <pre className="mono">{les.adversarial_test_template}</pre>
                          </details>
                        )}

                        <div className="lesson-card-footer">
                          <span className="mono refine-muted" style={{ fontSize: 11.5 }}>
                            {les.evidence_run_ids && les.evidence_run_ids.length > 0
                              ? `Evidence: ${les.evidence_run_ids.length} ${
                                  les.evidence_run_ids.length === 1 ? 'run' : 'runs'
                                }`
                              : `Target: ${les.promoted_target || 'AGENTS.md'}`}
                          </span>
                          <div className="lesson-card-actions">
                            {les.status === 'pending' ? (
                              <>
                                <button
                                  type="button"
                                  className="btn btn-sm btn-ghost"
                                  disabled={acting || harvestingLessons}
                                  onClick={() => void handleDismissLesson(les.id)}
                                >
                                  Dismiss
                                </button>
                                <button
                                  type="button"
                                  className="btn btn-sm btn-primary"
                                  disabled={acting || harvestingLessons}
                                  onClick={() => void handlePromoteLesson(les.id)}
                                >
                                  {acting ? (
                                    <Loader2 size={13} className="spin" />
                                  ) : (
                                    <Check size={13} />
                                  )}
                                  <span>
                                    {acting ? 'Promoting…' : 'Promote to Repo Invariants'}
                                  </span>
                                </button>
                              </>
                            ) : les.promoted_pr_url ? (
                              <a
                                href={les.promoted_pr_url}
                                target="_blank"
                                rel="noreferrer"
                                className="btn btn-sm"
                              >
                                <ExternalLink size={12} />
                                <span>View PR</span>
                              </a>
                            ) : null}
                          </div>
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>

            <div className="modal-footer">
              <span className="modal-footer-hint">Press Esc or click outside to close</span>
              <div className="modal-footer-actions">
                <button
                  id="btn-close-lessons-footer"
                  type="button"
                  className="btn"
                  onClick={() => setLessonsOpen(false)}
                >
                  Close
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Overlay Scaffold Modal */}
      {scaffoldPreview && (
        <div
          className="modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-labelledby="scaffold-modal-title"
          onClick={(e) => {
            if (e.target === e.currentTarget) setScaffoldPreview(null)
          }}
        >
          <div className="modal-panel" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <div style={{ minWidth: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <Code2 size={17} />
                  <h2 id="scaffold-modal-title" className="panel-title">
                    Starter Repo Refinement Overlay
                  </h2>
                </div>
                <p className="modal-subtitle mono">{scaffoldPreview.path}</p>
              </div>
              <button
                id="btn-close-scaffold-header"
                type="button"
                className="btn btn-sm modal-close-btn"
                onClick={() => setScaffoldPreview(null)}
                aria-label="Close overlay scaffold preview"
                title="Close (Esc)"
              >
                <X size={15} />
                <span>Close</span>
              </button>
            </div>
            <div className="modal-body">
              <pre className="refine-code-block mono">{scaffoldPreview.content}</pre>
            </div>
            <div className="modal-footer">
              <span className="modal-footer-hint">Press Esc or click outside to close</span>
              <div className="modal-footer-actions">
                <button type="button" className="btn" onClick={() => setScaffoldPreview(null)}>
                  Close
                </button>
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={isBusy}
                  onClick={() => void handleScaffoldOverlay(true)}
                >
                  Open PR in {activeRepo}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </section>
  )
})
