"""Thread-safe runtime controller and SSE event hub for the VibeFab web UI."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
import secrets
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx

from vibefab.audit import (
    AuditStore,
    build_lifecycle_steps,
    classify_role_event,
    compute_run_provenance,
    event_uncached_tokens,
    format_findings_counts,
    normalize_lifecycle_stage,
)
from vibefab.config import FactoryConfig, NotificationsConfig
from vibefab.coordination import (
    ActiveRunScope,
    FactoryPauseController,
    RepoCoordinator,
    ResumeCheckpointBox,
    RunSuspendedError,
    build_issue_scope,
    default_coordinator,
    get_current_run_context,
    merge_active_run_scopes,
    run_execution_control,
    run_log_context,
)
from vibefab.frontier import FrontierProviderRegistry
from vibefab.github_auth import (
    GitHubAppCredentialsStore,
    GitHubAuthProvider,
    build_github_app_manifest,
    create_github_auth_provider,
    exchange_manifest_code,
    manifest_creation_url,
    resolve_webhook_auto_run,
    resolve_webhook_secret,
    verify_github_webhook_signature,
)
from vibefab.github_client import (
    GitHubControlPlane,
    RestGitHubClient,
    ensure_default_labels_best_effort,
)
from vibefab.hw_scheduler import ActiveWorkerSnapshot, HardwareAdmissionController
from vibefab.issue_parser import parse_issue_metadata
from vibefab.llm import LLMGateway
from vibefab.models import (
    GitHubIssue,
    RoleName,
    RunSummary,
    StatusLabel,
    ThroughputStats,
    TokenUsage,
)
from vibefab.notifications import (
    NotificationService,
    merge_notifications_update,
    sanitize_notifications_config,
)
from vibefab.orchestrator import FactoryOrchestrator, select_non_conflicting_candidates
from vibefab.pause_store import PauseStore
from vibefab.refinement import (
    RefinementEngine,
    RefinementStore,
)
from vibefab.scheduler import (
    select_next_work_items,
    validate_direct_run_eligibility,
)
from vibefab.summarizer import HumanSummarizerService
from vibefab.system_audit import SystemAuditEngine
from vibefab.ui.board import build_board_payload, build_issue_detail_payload
from vibefab.ui.repos import (
    UISettingsStore,
    fetch_github_user_repos,
    scan_local_repos,
    validate_repo_full_name,
)
from vibefab.ui.system_stats import SystemStatsCollector

logger = logging.getLogger(__name__)

_ISSUE_NUM_REF_RE = re.compile(r"#?(\d+)")
_RESCOPE_CHILDREN_RE = re.compile(r"child issue\(s\):\s*(.+?)(?:\.|$)", re.IGNORECASE)
_UAT_ROUND_RE = re.compile(r"round\s+(\d+(?:/\d+)?)", re.IGNORECASE)

# SSE event types representing state transitions that must never be evicted by high-frequency
# logs or telemetry when a slow/backgrounded client's bounded SSE queue fills up.
_SSE_CRITICAL_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "_shutdown",
        "snapshot",
        "repo_switched",
        "worker_state",
        "daemon_state",
        "factory_pause_state",
        "run_started",
        "run_finished",
        "run_error",
        "refinement_session_updated",
        "system_audit_started",
        "system_audit_completed",
        "system_audit_failed",
        "system_audit_updated",
        "board_updated",
        "notification",
        "notifications_updated",
        "notification_settings_updated",
        "profile_switched",
        "github_auth_updated",
        "repos_updated",
    }
)


def _enqueue_sse_event(
    queue: asyncio.Queue[dict[str, Any]],
    event: dict[str, Any],
) -> bool:
    """Enqueue an SSE event onto a bounded subscriber queue without evicting critical events.

    Returns ``True`` if backpressure caused any event to be dropped/evicted so the SSE stream
    handler can emit a fresh ``snapshot`` resync once the client resumes reading.
    """
    if not queue.full():
        try:
            queue.put_nowait(event)
            return False
        except asyncio.QueueFull:
            pass

    ev_type = str(event.get("type") or "")
    is_critical = ev_type in _SSE_CRITICAL_EVENT_TYPES

    buffered: list[dict[str, Any]] = []
    while True:
        try:
            buffered.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            break

    non_critical_idx = next(
        (
            idx
            for idx, item in enumerate(buffered)
            if str(item.get("type") or "") not in _SSE_CRITICAL_EVENT_TYPES
        ),
        None,
    )

    if is_critical:
        if non_critical_idx is not None:
            buffered.pop(non_critical_idx)
        elif buffered:
            evict_idx = next(
                (idx for idx, item in enumerate(buffered) if item.get("type") != "_shutdown"),
                0,
            )
            buffered.pop(evict_idx)
        buffered.append(event)
    elif non_critical_idx is not None:
        buffered.pop(non_critical_idx)
        buffered.append(event)

    for item in buffered:
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(item)
    return True


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError:
        return None


def _normalize_pipeline_stage_key(stage: str | None) -> str:
    s = (stage or "").strip().lower()
    if s in {"spec", "product_owner"}:
        return "spec"
    if s in {"plan", "architect"}:
        return "plan"
    if s in {
        "build",
        "developer",
        "fallback_unblock",
        "build_verification",
        "developer_verification",
    }:
        return "build"
    if s in {"test", "qa_tester", "qa_gate"}:
        return "test"
    if s in {
        "review",
        "code_review",
        "security_review",
        "adversarial_security",
        "adversarial_security_review",
        "ux_ui_review",
        "code_reviewer",
        "security_reviewer",
        "ux_ui_reviewer",
        "specialist_reviewers",
    }:
        return "review"
    if s in {"accept", "internal_uat"}:
        return "accept"
    if s in {"publish", "publish_pr", "ready_for_merge", "ready_for_uat"}:
        return "publish"
    if s in {"merge", "external_uat", "parent_accept"}:
        return "merge"
    return s


def _infer_last_run_skipped_stages(
    last_dict: dict[str, Any],
    role_events: list[dict[str, Any]],
) -> dict[str, str]:
    """Infer skipped pipeline stages for a completed run from its recorded role events."""
    skipped: dict[str, str] = {}
    seen_spec = False
    last_build_idx = -1
    last_fallback_idx = -1
    last_review_idx = -1
    last_accept_idx = -1

    for idx, ev in enumerate(role_events):
        raw_role = str(ev.get("role") or ev.get("stage") or "").strip().lower()
        norm = _normalize_pipeline_stage_key(raw_role)
        if norm == "spec":
            seen_spec = True
        elif norm == "build":
            last_build_idx = idx
            if raw_role == "fallback_unblock":
                last_fallback_idx = idx
        elif norm == "review":
            last_review_idx = idx
        elif norm == "accept":
            last_accept_idx = idx

    if bool(last_dict.get("is_rework")) and not seen_spec:
        skipped["spec"] = "Rework run: re-entering at Plan on existing PR branch; skipping Spec."

    final_status = str(last_dict.get("final_status") or "").strip().lower()
    reached_publish_or_merge = final_status in {
        "status:ready-for-merge",
        "status:ready-for-uat",
        "status:done",
    }
    if reached_publish_or_merge and last_build_idx >= 0:
        skip_reason = (
            "Frontier Build Track: Frontier Assist built and deterministic Test passed — "
            "skipping redundant local Review and Accept."
            if last_fallback_idx >= 0 and last_fallback_idx == last_build_idx
            else (
                "Fast Rework Track: deterministic Test passed on Merge rework — "
                "skipping redundant local Review and Accept."
            )
        )
        if last_review_idx < last_build_idx:
            skipped["review"] = skip_reason
        if last_accept_idx < last_build_idx:
            skipped["accept"] = skip_reason

    return skipped


def _compute_duration_seconds(
    started_at: str | None,
    finished_at: str | None,
    *,
    is_live: bool = False,
) -> float:
    start_dt = _parse_iso_dt(started_at)
    if start_dt is None:
        return 0.0
    end_dt = _parse_iso_dt(finished_at) if finished_at else (datetime.now(UTC) if is_live else None)
    if end_dt is None or end_dt < start_dt:
        return 0.0
    return round((end_dt - start_dt).total_seconds(), 1)


def _extract_issue_status_label(issue: GitHubIssue | None) -> str | None:
    if issue is None:
        return None
    managed = StatusLabel.all_managed_values()
    for lbl in issue.labels:
        if lbl.lower() in managed:
            return StatusLabel.from_value(lbl).value
    return None


def _parse_split_from_value(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    if isinstance(raw, str):
        m = _ISSUE_NUM_REF_RE.search(raw.strip())
        if m:
            num = int(m.group(1))
            return num if num > 0 else None
    return None


def _is_dev_build_retry_event(rw: dict[str, Any]) -> bool:
    if bool(rw.get("is_dev_retry")):
        return True
    gate = str(rw.get("rejecting_gate") or "").strip().lower()
    return gate in {"build_verification", "developer_verification"}


def _describe_gate_failure_plain(rw: dict[str, Any]) -> tuple[str, str, str]:
    """Return `(fix_phrase, after_phrase, gate_kind)` for an in-run rework or build-retry event."""
    gate = str(rw.get("rejecting_gate") or "").strip().lower()
    summary = str(rw.get("summary") or "").strip()
    feedback = str(rw.get("feedback") or "").strip()
    combined = f"{summary} {feedback}".lower()

    if gate in {"accept", "internal_uat"}:
        return "Addressing acceptance feedback", "after acceptance fixes", "accept"
    if gate in {"test", "qa_tester", "qa_gate"}:
        if any(tok in combined for tok in ("integrity", "carve_out", "conformance", "stub")):
            return "Fixing integrity check issues", "after fixing integrity issues", "test"
        if any(tok in combined for tok in ("ui verification", "console error", "page error")):
            return "Fixing failed UI checks", "after fixing UI checks", "test"
        return "Fixing failed tests", "after fixing tests", "test"
    if gate in {"build_verification", "developer_verification"}:
        if "zero file modifications" in combined:
            return "Retrying build after no file changes", "after build retry", "build"
        if any(tok in combined for tok in ("lint", "ruff", "oxlint", "eslint", "clippy")):
            return "Fixing failed lint checks", "after fixing lint checks", "build"
        if any(tok in combined for tok in ("typecheck", "mypy", "tsc", "type error")):
            return "Fixing type errors", "after fixing type errors", "build"
        return "Fixing failed build checks", "after fixing build checks", "build"
    if gate == "adversarial_security" or "adversarial security" in combined or "frontier security" in combined:
        return "Addressing security audit feedback", "after security fixes", "review"
    if gate in {"security_review", "security_reviewer"} or "[security" in combined or "security_review" in combined:
        return "Addressing security review feedback", "after security fixes", "review"
    if gate in {"ux_ui_review", "ux_ui_reviewer"} or "[ux" in combined or "ux_ui" in combined:
        return "Addressing UX/UI review feedback", "after UX/UI fixes", "review"
    if gate in {"review", "code_review", "code_reviewer"} or "review" in gate:
        return "Addressing code review feedback", "after review fixes", "review"
    return "Addressing gate feedback", "after rework", "other"


def _describe_initial_stage_phrase(active_run: dict[str, Any]) -> str:
    stage = str(active_run.get("current_stage") or "").strip().lower()
    is_frontier = str(active_run.get("active_tier") or "").strip().lower() == "frontier"
    pr_num = active_run.get("pr_number") or active_run.get("existing_pr_number")
    pr_tag = f"PR #{pr_num}" if pr_num else "pull request"
    if stage in {"workspace_prep", "init"}:
        return "setting up workspace"
    if stage in {"spec", "product_owner"}:
        return "checking requirements"
    if stage in {"plan", "architect"}:
        return "planning with Frontier" if is_frontier else "creating implementation plan"
    if stage in {"build", "developer"}:
        active_step = active_run.get("active_build_step")
        if isinstance(active_step, dict) and int(active_step.get("total_steps") or 0) >= 2:
            return f"building step {active_step.get('step_index')}/{active_step.get('total_steps')}"
        return "implementing changes locally"
    if stage in {"test", "qa_tester", "qa_gate"}:
        return "running tests and lint checks"
    if stage in {"adversarial_security", "adversarial_security_review"}:
        return "running Frontier security audit"
    if stage in {"security_review", "security_reviewer"}:
        return "running security review"
    if stage in {"ux_ui_review", "ux_ui_reviewer"}:
        return "running UX/UI review"
    if stage in {"review", "code_review", "code_reviewer"}:
        return "reviewing changes"
    if stage in {"accept", "internal_uat"}:
        return "checking acceptance criteria"
    if stage in {"publish", "publish_pr"}:
        return f"publishing {pr_tag}"
    if stage in {"merge", "external_uat"}:
        rd = active_run.get("router_decisions")
        pre_merge = rd.get("pre_merge") if isinstance(rd, dict) else None
        if isinstance(pre_merge, dict) and pre_merge.get("route") == "local_auto_merge":
            return f"auto-merging PR #{pr_num} locally" if pr_num else "auto-merging locally"
        return f"running Merge gate checks on PR #{pr_num}" if pr_num else "running Merge gate checks"
    return ""


def build_iteration_summary(active_run: dict[str, Any]) -> str:
    """Return a concise plain-English phrase describing what the current iteration is doing."""
    split_from = _parse_split_from_value(active_run.get("split_from"))
    is_followup = bool(active_run.get("is_parent_acceptance_followup", False))
    is_rework = bool(active_run.get("is_rework", False))
    is_standalone_uat = bool(active_run.get("is_standalone_uat", False)) or str(
        active_run.get("run_id") or ""
    ).startswith("uat-")
    prior_runs = max(0, int(active_run.get("prior_run_count") or 0))
    stage = str(active_run.get("current_stage") or "").strip().lower()
    pr_num = active_run.get("pr_number") or active_run.get("existing_pr_number")
    pr_ref = f"PR #{pr_num}" if pr_num else None

    # 1. Parent story final Frontier checks
    if stage == "parent_accept":
        target_parent = _parse_split_from_value(active_run.get("parent_accept_issue_number")) or split_from
        if target_parent is not None:
            return f"Running final story checks on #{target_parent}."
        return "Running final story checks."

    # 2. Rescope / breakdown
    if stage in {"rescope", "rescoper"}:
        return "Splitting into smaller tasks."

    # 2b. Frontier Block Resolver
    if stage in {"block_resolver", "resolve_block"}:
        return "Diagnosing and resolving block with Frontier."

    # 3. Standalone Merge gate check
    if is_standalone_uat:
        return f"Running Merge gate checks on {pr_ref}." if pr_ref else "Running Merge gate checks."

    rework_events = [
        ev for ev in (active_run.get("rework_events") or []) if isinstance(ev, dict)
    ]
    latest_rw = rework_events[-1] if rework_events else None
    is_in_build_stage = stage in {"build", "developer", "fallback_unblock"}

    # 4. Frontier assist active
    if stage == "fallback_unblock":
        if latest_rw is not None:
            fix_phrase, _, _ = _describe_gate_failure_plain(latest_rw)
            lower_fix = f"{fix_phrase[0].lower()}{fix_phrase[1:]}" if fix_phrase else ""
            return f"Frontier assist {lower_fix}."
        return "Frontier assist finishing the build."

    # 5. In-run rework or active build retry
    effective_rw: dict[str, Any] | None = None
    if latest_rw is not None and (not _is_dev_build_retry_event(latest_rw) or is_in_build_stage):
        effective_rw = latest_rw
    else:
        for ev in reversed(rework_events):
            if not _is_dev_build_retry_event(ev):
                effective_rw = ev
                break

    if effective_rw is not None:
        fix_phrase, after_phrase, gate_kind = _describe_gate_failure_plain(effective_rw)
        if stage in {"test", "qa_tester", "qa_gate"}:
            return "Re-running tests." if gate_kind == "test" else f"Re-running tests {after_phrase}."
        if stage in {
            "review",
            "code_review",
            "security_review",
            "adversarial_security",
            "adversarial_security_review",
            "ux_ui_review",
            "code_reviewer",
            "security_reviewer",
            "ux_ui_reviewer",
        }:
            return (
                "Re-reviewing changes."
                if gate_kind == "review"
                else f"Re-reviewing changes {after_phrase}."
            )
        if stage in {"accept", "internal_uat"}:
            return (
                "Re-checking acceptance criteria."
                if gate_kind == "accept"
                else f"Re-checking acceptance criteria {after_phrase}."
            )
        if stage in {"publish", "publish_pr"}:
            return "Publishing updated changes."
        if stage in {"merge", "external_uat"}:
            return (
                f"Running Merge gate on updated {pr_ref}."
                if pr_ref
                else "Running Merge gate on updated changes."
            )
        return f"{fix_phrase}."

    # 6. Cross-run PR rework (`status:changes-requested`)
    if is_rework:
        rework_source = str(active_run.get("rework_source") or "").strip().lower()
        if rework_source == "ci_failed":
            return f"Fixing failed CI checks on {pr_ref}." if pr_ref else "Fixing failed CI checks."
        if rework_source == "merge_gate":
            return (
                f"Addressing Merge gate feedback on {pr_ref}."
                if pr_ref
                else "Addressing Merge gate feedback."
            )
        if rework_source == "human_review":
            return (
                f"Addressing review feedback on {pr_ref}."
                if pr_ref
                else "Addressing PR review feedback."
            )
        return (
            f"Addressing requested changes on {pr_ref}."
            if pr_ref
            else "Addressing requested changes."
        )

    # 7. Initial pass or retry pass
    stage_phrase = _describe_initial_stage_phrase(active_run)
    if prior_runs > 0:
        return (
            f"Attempt #{prior_runs + 1} — {stage_phrase}."
            if stage_phrase
            else f"Retrying (attempt #{prior_runs + 1})."
        )
    if is_followup:
        prefix = f"Follow-up from story #{split_from}" if split_from is not None else "Story follow-up"
        return f"{prefix} — {stage_phrase}." if stage_phrase else f"{prefix}."
    if stage_phrase:
        return f"{stage_phrase[0].upper()}{stage_phrase[1:]}."
    return "Running initial pass."


CustomRunnerFn = Callable[
    [int | None, bool, str, Callable[[dict[str, Any]], None]],
    RunSummary | None,
]
CustomUATRunnerFn = Callable[
    [
        int,
        str | None,
        str | None,
        str | None,
        str | None,
        bool | None,
        Callable[[dict[str, Any]], None],
    ],
    RunSummary,
]


class _RuntimeLogHandler(logging.Handler):
    """Forwards `vibefab` logger records to the UI runtime event hub."""

    def __init__(self, runtime: FactoryRuntimeManager) -> None:
        super().__init__(level=logging.INFO)
        self._runtime = runtime

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._runtime.push_log(
                level=record.levelname.lower(),
                logger_name=record.name,
                message=msg,
            )
        except Exception:  # noqa: BLE001
            pass


class _BoardFetchFlight:
    """Single-flight state for an in-progress GitHub board fetch."""

    def __init__(
        self,
        *,
        repo_generation: int,
        version: int,
        broadcast_on_finish: bool,
    ) -> None:
        self.repo_generation = repo_generation
        self.version = version
        self.broadcast_on_finish = broadcast_on_finish
        self.done = threading.Event()
        self.result: dict[str, Any] | None = None
        self.error: BaseException | None = None


class FactoryRuntimeManager:
    """Manages active runs, polling daemon lifecycle, board caching, and live SSE streaming."""

    def __init__(
        self,
        config: FactoryConfig,
        github: GitHubControlPlane | None = None,
        audit: AuditStore | None = None,
        orchestrator_factory: Callable[
            [FactoryConfig, Callable[[dict[str, Any]], None]], FactoryOrchestrator
        ]
        | None = None,
        custom_runner: CustomRunnerFn | None = None,
        custom_uat_runner: CustomUATRunnerFn | None = None,
        custom_rescope_runner: Callable[..., RunSummary] | None = None,
        custom_block_resolver_runner: Callable[..., RunSummary] | None = None,
        demo_mode: bool = False,
        demo_merge_fn: Callable[[int], dict[str, Any]] | None = None,
        board_cache_ttl_seconds: float | None = None,
        board_updated_debounce_seconds: float | None = None,
        auth: GitHubAuthProvider | None = None,
        system_audit_registry: FrontierProviderRegistry | None = None,
        summarizer_gateway: LLMGateway | None = None,
    ) -> None:
        self.config = config
        self.demo_mode = demo_mode
        self._custom_runner = custom_runner
        self._custom_uat_runner = custom_uat_runner
        self._custom_rescope_runner = custom_rescope_runner
        self._custom_block_resolver_runner = custom_block_resolver_runner
        self._demo_merge_fn = demo_merge_fn
        self._orchestrator_factory = orchestrator_factory

        self._initial_target_repo = config.target_repo
        self._initial_default_branch = config.default_branch
        self._initial_clone_url = config.repo_clone_url
        self._settings_store = UISettingsStore(config.ui_settings_path)
        self._app_store = GitHubAppCredentialsStore(config.state_dir)
        self._repos_dir: Path | None = config.repos_dir
        self._custom_repos: list[dict[str, Any]] = []
        self._health_dismissals: dict[str, dict[str, str]] = {}

        if not demo_mode:
            saved = self._settings_store.load()
            if saved.get("repos_dir"):
                self._repos_dir = Path(str(saved["repos_dir"]))
                self.config.repos_dir = self._repos_dir
            if saved.get("custom_repos"):
                self._custom_repos = list(saved["custom_repos"])
            saved_dismissals = saved.get("factory_health_dismissals")
            if isinstance(saved_dismissals, dict):
                for rk, mapping in saved_dismissals.items():
                    if isinstance(rk, str) and isinstance(mapping, dict):
                        self._health_dismissals[rk.lower()] = {
                            str(ak): str(ts)
                            for ak, ts in mapping.items()
                            if isinstance(ak, str) and isinstance(ts, str) and ts.strip()
                        }
            if saved.get("active_repo") and github is None:
                restored_repo = str(saved["active_repo"])
                self.config.target_repo = restored_repo
                if saved.get("active_default_branch"):
                    self.config.default_branch = str(saved["active_default_branch"])
                if restored_repo.lower() != self._initial_target_repo.lower():
                    self.config.repo_clone_url = None
            saved_profile = saved.get("active_profile")
            if isinstance(saved_profile, str) and saved_profile in self.config.profiles:
                self.config.active_profile = saved_profile
            saved_notifications = saved.get("notifications")
            if isinstance(saved_notifications, dict):
                try:
                    self.config.notifications = NotificationsConfig.model_validate(
                        saved_notifications
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Ignoring invalid persisted notifications settings: %s", exc)

        self.audit = audit or AuditStore(
            db_path=config.audit_db_path,
            artifacts_dir=config.audit_artifacts_dir,
        )
        self.notifications = NotificationService(
            audit=self.audit,
            config_provider=lambda: self.config.notifications,
            on_notification=self._on_notification_created,
        )
        self.refinement_store = RefinementStore(db_path=self.audit.db_path)
        self.refinement_engine = RefinementEngine(
            config=self.config,
            store=self.refinement_store,
            github_provider=lambda: self.github,
            repo_path_resolver=self._resolve_local_repo_path,
            audit_store=self.audit,
            on_system_audit_updated=self._broadcast_system_audit_updated,
            demo_mode=self.demo_mode,
        )
        self.system_audit_engine = SystemAuditEngine(
            config=self.config,
            audit_store=self.audit,
            repo_path_resolver=self._resolve_local_repo_path,
            registry=system_audit_registry,
            notifications=self.notifications,
            git_token_provider=self._resolve_git_token,
            refinement_engine=self.refinement_engine,
            github_provider=lambda: self.github,
            on_remediation_published=self._on_system_audit_remediation_published,
            demo_mode=self.demo_mode,
        )
        self.summarizer = HumanSummarizerService(
            audit=self.audit,
            config_provider=lambda: self.config,
            worker_busy_provider=self.is_worker_busy,
            gateway=summarizer_gateway,
            demo_mode=self.demo_mode,
        )
        self._injected_auth = auth is not None
        self._auth_provider: GitHubAuthProvider | None = auth
        self._github_instance: GitHubControlPlane | None = github
        self._manifest_states: dict[str, dict[str, Any]] = {}
        self._board_cache_ttl = (
            0.0
            if demo_mode
            else (board_cache_ttl_seconds if board_cache_ttl_seconds is not None else 30.0)
        )
        self._board_updated_debounce_seconds = (
            0.0
            if demo_mode
            else (
                board_updated_debounce_seconds
                if board_updated_debounce_seconds is not None
                else 1.0
            )
        )

        self._lock = threading.RLock()
        self._worker_running = False
        self._worker_thread: threading.Thread | None = None
        self._active_run: dict[str, Any] | None = None
        self._active_runs: dict[str, dict[str, Any]] = {}
        self._run_metrics: dict[str, dict[str, Any]] = {}
        self._active_worker_slots: dict[str, dict[str, Any]] = {}
        self._coordinator: RepoCoordinator = default_coordinator()
        self._pause_store: PauseStore = PauseStore(config.state_dir)
        self._pause_controller: FactoryPauseController = FactoryPauseController()
        self._pause_controller.add_listener(self._on_pause_state_changed)
        self._suspended_runs: dict[str, dict[str, Any]] = {}
        self._saved_daemon_resume: dict[str, Any] = {}
        self._sse_closing = False
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False
        self._in_flight_tier: str = "local"
        self._in_flight_uncached: int = 0
        self._committed_gen_seconds: float = 0.0
        self._committed_comp_tokens: int = 0
        self._last_run: dict[str, Any] | None = None
        self._last_error: str | None = None

        self._daemon_thread: threading.Thread | None = None
        self._daemon_stop = threading.Event()
        self._daemon_wake = threading.Event()
        self._daemon_state: dict[str, Any] = {
            "running": False,
            "paused": False,
            "interval_seconds": config.poll_interval_seconds,
            "profile": config.active_profile,
            "polls": 0,
            "completed_runs": 0,
            "started_at": None,
            "next_poll_at": None,
        }

        self._logs: deque[dict[str, Any]] = deque(maxlen=400)
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = []
        self._overflowed_subscribers: set[int] = set()
        self._system_stats = SystemStatsCollector(
            demo_mode=demo_mode,
            disk_path=config.state_dir,
            is_busy_fn=lambda: bool(self._active_worker_slots or self._active_runs or self._worker_running),
        )
        self._hw_controller = HardwareAdmissionController(
            config=config.parallel,
            stats_collector=self._system_stats,
        )
        self._stats_interval_seconds: float = max(
            1.0, float(config.parallel.telemetry_sample_interval_seconds)
        )
        self._stats_stop = threading.Event()
        self._stats_thread: threading.Thread | None = None
        self._closed = False

        self._board_cache: dict[str, Any] | None = None
        self._board_cache_at: float = 0.0
        self._board_stale_cache: dict[str, Any] | None = None
        self._board_repo_generation: int = 0
        self._board_version: int = 0
        self._board_refresh_lock = threading.Lock()
        self._board_refresh_in_flight: _BoardFetchFlight | None = None
        self._board_updated_last_broadcast: float = 0.0
        self._board_updated_timer: threading.Timer | None = None
        self._board_updated_pending_payload: dict[str, Any] | None = None
        self._refinement_sync_lock = threading.Lock()
        self._refinement_fetch_timestamps: dict[str, float] = {}

        self._log_handler = _RuntimeLogHandler(self)
        self._log_handler.setFormatter(logging.Formatter("%(message)s"))
        pkg_logger = logging.getLogger("vibefab")
        pkg_logger.addHandler(self._log_handler)
        if pkg_logger.level == logging.NOTSET or pkg_logger.level > logging.INFO:
            pkg_logger.setLevel(logging.INFO)

        # Hydrate last_run from AuditStore for active repo if available.
        recent = self.audit.list_runs(limit=1, target_repo=self.config.target_repo)
        if recent:
            self._last_run = self._hydrate_last_run_summary(recent[0])

        # Hydrate persisted pause state & durably parked runs from disk BEFORE worktree GC.
        saved_pause = self._pause_store.load()
        if saved_pause.get("paused") or saved_pause.get("paused_runs"):
            self._hydrate_paused_state_from_disk(saved_pause)

        # Reclaim any orphaned worktrees and sandbox containers left behind by prior crashes/restarts.
        if not demo_mode:
            from vibefab.workspace.docker_runner import prune_orphaned_containers
            from vibefab.workspace.git_worktree import prune_orphaned_worktrees

            keep_paths = self._pause_store.protected_worktree_paths()
            try:
                prune_orphaned_worktrees(
                    self.config.workspaces_dir,
                    keep_paths=keep_paths or None,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Startup orphaned worktree cleanup failed: %s", exc)
            for backend in ("docker", "podman"):
                if backend in self.config.sandbox.allowed_backends:
                    try:
                        prune_orphaned_containers(runtime_binary=backend)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Startup orphaned %s container cleanup failed: %s", backend, exc)

        # If the previous server instance drained cleanly on SIGTERM (`auto_resume_on_start=True`),
        # automatically resume all checkpointed runs and restart the daemon now that worktree GC
        # has finished safely preserving their worktrees.
        if (
            not demo_mode
            and saved_pause.get("paused")
            and saved_pause.get("auto_resume_on_start")
        ):
            logger.info(
                "Auto-resuming factory state saved during graceful shutdown "
                "(%d parked run(s), daemon_was_running=%s).",
                len(self._suspended_runs),
                bool(self._saved_daemon_resume.get("was_running")),
            )
            self.resume_factory()

    def _build_hydrated_paused_run_card(
        self,
        run_id: str,
        meta: dict[str, Any],
        *,
        default_paused_at: str | None = None,
        default_reason: str = "",
    ) -> dict[str, Any]:
        """Build a complete UI ActiveRunState dictionary from a persisted paused run record."""
        now_iso = datetime.now(UTC).isoformat()
        paused_at = str(meta.get("paused_at") or default_paused_at or now_iso)
        stage = str(meta.get("stage") or "workspace_prep")
        detail = str(meta.get("detail") or "Paused before server restart — ready to resume.")
        raw_snap = meta.get("active_run_snapshot")
        base: dict[str, Any] = dict(raw_snap) if isinstance(raw_snap, dict) else {}
        base["run_id"] = run_id
        if "issue_number" not in base or base["issue_number"] is None:
            base["issue_number"] = meta.get("issue_number")
        base.setdefault(
            "issue_title",
            str(meta.get("issue_title") or f"Issue #{meta.get('issue_number') or '?'}"),
        )
        base.setdefault("branch_name", str(meta.get("branch_name") or ""))
        base.setdefault("is_rework", bool(meta.get("is_rework", False)))
        base.setdefault("profile", str(meta.get("profile") or self.config.active_profile))
        base.setdefault("started_at", paused_at)
        base.setdefault("current_stage", stage)
        base["current_phase"] = "paused"
        base["current_action"] = detail
        base["paused"] = True
        base["pause_requested"] = bool(meta.get("individually_paused", False))
        base["paused_at"] = paused_at
        base["paused_reason"] = str(base.get("paused_reason") or default_reason or "")
        base["paused_stage"] = stage
        base["paused_detail"] = detail
        base.setdefault("total_paused_seconds", 0.0)
        base.setdefault("last_activity_at", paused_at)
        base.setdefault("action_started_at", paused_at)
        base.setdefault("rework_cycles", 0)
        base.setdefault("max_rework_cycles", self.config.guardrails.max_rework_cycles)
        base.setdefault("max_wall_time_seconds", self.config.guardrails.max_wall_time_seconds)
        base.setdefault("max_tokens", self.config.guardrails.max_tokens_per_issue)
        base.setdefault("max_cost_usd", self.config.guardrails.max_cost_usd_per_issue)
        raw_budget_snap = meta.get("budget")
        budget_snap: dict[str, Any] = raw_budget_snap if isinstance(raw_budget_snap, dict) else {}
        if "usage" not in base or not isinstance(base.get("usage"), dict):
            base["usage"] = dict(budget_snap.get("usage") or TokenUsage().model_dump())
        if "throughput" not in base or not isinstance(base.get("throughput"), dict):
            base["throughput"] = {
                **ThroughputStats().model_dump(),
                "streaming_state": "idle",
                "current_tps": 0.0,
                "recent_points": [],
            }
        else:
            tp = dict(base["throughput"])
            tp["streaming_state"] = "idle"
            tp["current_tps"] = 0.0
            tp.setdefault("recent_points", [])
            base["throughput"] = tp
        base.setdefault("stages", [])
        if not base["stages"]:
            try:
                recorded_events = self.audit.get_role_events(run_id)
            except Exception:  # noqa: BLE001
                recorded_events = []
            hydrated_stages: list[dict[str, Any]] = []
            for ev in recorded_events:
                if not isinstance(ev, dict):
                    continue
                role_val = str(ev.get("role") or "")
                struct = ev.get("structured_output")
                struct_dict = struct if isinstance(struct, dict) else {}
                summary_text = str(
                    struct_dict.get("summary")
                    or struct_dict.get("plan_summary")
                    or struct_dict.get("rationale")
                    or ""
                ).strip()
                hydrated_stages.append(
                    {
                        "role": role_val,
                        "stage": _normalize_pipeline_stage_key(role_val),
                        "model": str(ev.get("model") or ""),
                        "iteration": int(ev.get("iteration") or 0),
                        "decision": str(ev.get("decision") or ""),
                        "rework_cycles": int(base.get("rework_cycles") or 0),
                        "usage": {
                            "prompt_tokens": int(ev.get("prompt_tokens") or 0),
                            "cached_tokens": int(ev.get("cached_tokens") or 0),
                            "completion_tokens": int(ev.get("completion_tokens") or 0),
                            "estimated_cost_usd": float(ev.get("estimated_cost_usd") or 0.0),
                        },
                        "summary": summary_text[:280],
                        "timestamp": str(ev.get("created_at") or paused_at),
                    }
                )
            if hydrated_stages:
                base["stages"] = hydrated_stages
        base.setdefault("activities", [])
        base.setdefault("dev_commands", [])
        base.setdefault("qa_commands", [])
        base.setdefault("rework_events", [])
        base.setdefault("skipped_stages", {})
        if not base["skipped_stages"] and base["stages"]:
            try:
                inferred_skipped = _infer_last_run_skipped_stages(
                    base, self.audit.get_role_events(run_id)
                )
                if inferred_skipped:
                    base["skipped_stages"] = inferred_skipped
            except Exception:  # noqa: BLE001
                pass
        base.setdefault("provenance", {})
        base.setdefault("router_decisions", {"plan": None, "pre_build": None, "pre_merge": None})
        return base

    def _hydrate_paused_state_from_disk(self, saved_pause: dict[str, Any]) -> None:
        """Restore persisted pause flag, parked run cards, and daemon resume config after restart."""
        global_paused = bool(saved_pause.get("paused", False))
        paused_at = saved_pause.get("paused_at") if global_paused else None
        reason = str(saved_pause.get("reason") or "") if global_paused else ""
        persisted_runs = saved_pause.get("paused_runs") or {}
        self._pause_controller.restore_from_disk(
            paused=global_paused,
            paused_at=paused_at,
            reason=reason,
            persisted_runs=persisted_runs,
        )
        with self._lock:
            if global_paused:
                self._daemon_state["paused"] = True
                if saved_pause.get("daemon_was_running"):
                    self._saved_daemon_resume = {
                        "was_running": True,
                        "interval_seconds": saved_pause.get("daemon_interval_seconds"),
                        "profile": saved_pause.get("daemon_profile"),
                    }
                    if saved_pause.get("daemon_interval_seconds") is not None:
                        self._daemon_state["interval_seconds"] = int(
                            saved_pause["daemon_interval_seconds"]
                        )
                    if saved_pause.get("daemon_profile"):
                        self._daemon_state["profile"] = str(saved_pause["daemon_profile"])
            for rid, raw_meta in persisted_runs.items():
                if not isinstance(raw_meta, dict):
                    continue
                if not global_paused and not bool(raw_meta.get("individually_paused", False)):
                    continue
                meta = dict(raw_meta)
                self._suspended_runs[rid] = meta
                card = self._build_hydrated_paused_run_card(
                    rid,
                    meta,
                    default_paused_at=paused_at,
                    default_reason=reason,
                )
                self._active_runs[rid] = card
            self._active_run = next(iter(self._active_runs.values()), None)
            self._worker_running = bool(self._active_runs)
        if global_paused or self._suspended_runs:
            logger.info(
                "Restored durable paused state from disk (global_paused=%s, %d parked run(s), daemon_was_running=%s).",
                global_paused,
                len(self._suspended_runs),
                bool(self._saved_daemon_resume.get("was_running")),
            )

    @property
    def github_auth(self) -> GitHubAuthProvider | None:
        if self.demo_mode:
            return None
        with self._lock:
            if self._auth_provider is None:
                self._auth_provider = create_github_auth_provider(self.config)
            return self._auth_provider

    @property
    def github(self) -> GitHubControlPlane:
        if self._github_instance is None:
            self._github_instance = RestGitHubClient(
                repo=self.config.target_repo,
                auth=self.github_auth,
                api_base=self.config.github.api_base,
            )
        return self._github_instance

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def is_sse_closing(self) -> bool:
        return self._closed or self._sse_closing

    def close_sse_streams(self) -> None:
        """Immediately signal all open `/api/stream` SSE streams to close so uvicorn can shut down cleanly."""
        with self._lock:
            self._sse_closing = True
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            if loop.is_closed():
                continue

            def _notify_shutdown(q: asyncio.Queue[dict[str, Any]] = queue) -> None:
                _enqueue_sse_event(q, {"type": "_shutdown"})

            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_notify_shutdown)

    def _collect_live_worker_run_ids(self) -> list[str]:
        with self._lock:
            ids: list[str] = []
            seen: set[str] = set()
            for slot in self._active_worker_slots.values():
                rid = str(slot.get("run_id") or "")
                if rid and rid not in seen:
                    ids.append(rid)
                    seen.add(rid)
            for rid in self._active_runs:
                if rid and rid not in self._suspended_runs and rid not in seen:
                    ids.append(rid)
                    seen.add(rid)
            return ids

    def graceful_shutdown(
        self,
        *,
        reason: str = "Graceful shutdown (SIGTERM)",
        timeout_seconds: float | None = None,
        abort_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Gracefully drain active runs on service stop (`SIGTERM`), checkpointing for auto-resume on restart.

        - If the user already manually paused the factory, preserves `auto_resume_on_start=False`
          so the server remains paused after restart until explicitly resumed.
        - If the factory is actively running (active runs or running daemon), engages the pause
          barrier with `auto_resume_on_start=True`, waits up to `timeout_seconds` for in-flight
          turns/commands to finish and persist `wip(pause):` + mid-step checkpoints, then unwinds
          workers cleanly via `RunSuspendedError` (preserving worktrees and `status:in-progress`).
        """
        with self._shutdown_lock:
            if self._shutdown_done:
                return {
                    "already_shutdown": True,
                    "all_parked": True,
                    "auto_resume_on_start": False,
                    "suspended_runs": 0,
                    "daemon_was_running": False,
                }
            self._shutdown_done = True

        self.close_sse_streams()

        eff_timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(self.config.guardrails.graceful_shutdown_timeout_seconds)
        )
        already_paused = self._pause_controller.is_paused
        with self._lock:
            daemon_was_running = bool(self._daemon_state.get("running")) or bool(
                self._saved_daemon_resume.get("was_running")
            )
            daemon_interval = self._daemon_state.get(
                "interval_seconds"
            ) or self._saved_daemon_resume.get("interval_seconds")
            daemon_profile = self._daemon_state.get("profile") or self._saved_daemon_resume.get(
                "profile"
            )
            has_live_workers = bool(self._active_worker_slots)
            has_active_runs = bool(self._active_runs)

        # Immediately prevent daemon from dispatching any new work during drain.
        self._daemon_stop.set()
        self._daemon_wake.set()

        all_parked = True
        auto_resume_flag = False
        should_persist_pause = already_paused or has_live_workers or has_active_runs or daemon_was_running

        if should_persist_pause:
            if not already_paused:
                auto_resume_flag = True
                logger.info(
                    "Graceful shutdown requested (%s): pausing new work and draining active runs "
                    "(timeout=%.1fs, auto_resume_on_start=True)...",
                    reason,
                    eff_timeout,
                )
                self._pause_controller.pause(reason=reason)
            else:
                # Preserve manual pause semantics (do NOT auto-resume on restart).
                existing_disk = self._pause_store.load()
                auto_resume_flag = bool(existing_disk.get("auto_resume_on_start", False))
                logger.info(
                    "Graceful shutdown while already paused (%s): preserving paused state on disk "
                    "(auto_resume_on_start=%s)...",
                    reason,
                    auto_resume_flag,
                )

            snap_state = self._pause_controller.snapshot()
            self._pause_store.set_paused(
                True,
                paused_at=snap_state.get("paused_at"),
                reason=str(snap_state.get("reason") or reason),
                auto_resume_on_start=auto_resume_flag,
                daemon_was_running=daemon_was_running,
                daemon_interval_seconds=(
                    int(daemon_interval) if daemon_interval is not None else None
                ),
                daemon_profile=(str(daemon_profile) if daemon_profile else None),
            )

            # Wait for every live worker to finish its current turn/command and park cleanly.
            all_parked = self._pause_controller.wait_until_all_parked(
                self._collect_live_worker_run_ids,
                timeout=eff_timeout,
                abort_event=abort_event,
            )
            if not all_parked:
                logger.warning(
                    "Graceful shutdown drain timed out after %.1fs with active worker(s) still in flight; "
                    "suspending parked runs and stopping remaining workers.",
                    eff_timeout,
                )

            with self._lock:
                active_snaps = {
                    rid: self._snapshot_active_run_unlocked(run_obj)
                    for rid, run_obj in self._active_runs.items()
                }
                worker_threads = [
                    th
                    for slot in self._active_worker_slots.values()
                    if isinstance((th := slot.get("thread")), threading.Thread) and th.is_alive()
                ]
                unparked_cancel_events: list[threading.Event] = []
                if not all_parked:
                    parked_ids = set(self._pause_controller.snapshot().get("paused_run_ids") or [])
                    for slot in self._active_worker_slots.values():
                        rid = str(slot.get("run_id") or "")
                        ev = slot.get("cancel_event")
                        if isinstance(ev, threading.Event) and (not rid or rid not in parked_ids):
                            unparked_cancel_events.append(ev)

            for rid, run_snap in active_snaps.items():
                self._pause_store.update_active_run_snapshot(rid, run_snap)

            self._pause_controller.remove_listener(self._on_pause_state_changed)
            self._pause_controller.suspend_for_shutdown()
            for ev in unparked_cancel_events:
                ev.set()

            join_deadline = time.monotonic() + 3.0
            for th in worker_threads:
                remaining = join_deadline - time.monotonic()
                if remaining <= 0:
                    break
                th.join(timeout=remaining)

        with self._lock:
            self._closed = True
            pending_timer = self._board_updated_timer
            self._board_updated_timer = None
            self._board_updated_pending_payload = None
        self._pause_controller.remove_listener(self._on_pause_state_changed)
        if pending_timer is not None:
            pending_timer.cancel()
        self.close_sse_streams()
        self._stop_stats_sampler()
        self.stop_daemon()
        logging.getLogger("vibefab").removeHandler(self._log_handler)

        suspended_count = len(self._pause_store.list_paused_runs()) if should_persist_pause else 0
        if should_persist_pause and not already_paused and not daemon_was_running and suspended_count == 0:
            self._pause_store.set_paused(False)
            auto_resume_flag = False
        logger.info(
            "Graceful shutdown complete (all_parked=%s, suspended_runs=%d, "
            "daemon_was_running=%s, auto_resume_on_start=%s).",
            all_parked,
            suspended_count,
            daemon_was_running,
            auto_resume_flag,
        )
        return {
            "already_shutdown": False,
            "all_parked": all_parked,
            "auto_resume_on_start": auto_resume_flag,
            "suspended_runs": suspended_count,
            "daemon_was_running": daemon_was_running,
        }

    def close(
        self,
        *,
        graceful: bool = False,
        reason: str = "Graceful shutdown",
        timeout_seconds: float | None = None,
    ) -> None:
        if graceful:
            self.graceful_shutdown(reason=reason, timeout_seconds=timeout_seconds)
            return
        with self._shutdown_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        is_paused = self._pause_controller.is_paused
        has_individual_pauses = self._pause_controller.has_individually_paused_runs
        with self._lock:
            self._closed = True
            self._sse_closing = True
            pending_timer = self._board_updated_timer
            self._board_updated_timer = None
            self._board_updated_pending_payload = None
            daemon_was_running = bool(self._daemon_state.get("running")) or bool(
                self._saved_daemon_resume.get("was_running")
            )
            daemon_interval = self._daemon_state.get(
                "interval_seconds"
            ) or self._saved_daemon_resume.get("interval_seconds")
            daemon_profile = self._daemon_state.get("profile") or self._saved_daemon_resume.get(
                "profile"
            )
            slot_cancel_pairs = [
                (str(slot.get("run_id") or ""), ev)
                for slot in self._active_worker_slots.values()
                if isinstance((ev := slot.get("cancel_event")), threading.Event)
            ]
            worker_threads = [
                th
                for slot in self._active_worker_slots.values()
                if isinstance((th := slot.get("thread")), threading.Thread) and th.is_alive()
            ]
            active_snaps = {
                rid: self._snapshot_active_run_unlocked(run_obj)
                for rid, run_obj in self._active_runs.items()
            }
        self._pause_controller.remove_listener(self._on_pause_state_changed)
        if is_paused:
            snap_state = self._pause_controller.snapshot()
            self._pause_store.set_paused(
                True,
                paused_at=snap_state.get("paused_at"),
                reason=str(snap_state.get("reason") or ""),
                daemon_was_running=daemon_was_running,
                daemon_interval_seconds=(
                    int(daemon_interval) if daemon_interval is not None else None
                ),
                daemon_profile=(str(daemon_profile) if daemon_profile else None),
            )
            for rid, run_snap in active_snaps.items():
                self._pause_store.update_active_run_snapshot(rid, run_snap)
            self._pause_controller.suspend_for_shutdown()
            deadline = time.monotonic() + 3.0
            for th in worker_threads:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                th.join(timeout=remaining)
        elif has_individual_pauses:
            for rid, run_snap in active_snaps.items():
                if self._pause_controller.is_run_individually_paused(rid):
                    self._pause_store.update_active_run_snapshot(rid, run_snap)
            for rid, ev in slot_cancel_pairs:
                if not self._pause_controller.is_run_individually_paused(rid):
                    ev.set()
            self._pause_controller.suspend_for_shutdown()
            deadline = time.monotonic() + 3.0
            for th in worker_threads:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                th.join(timeout=remaining)
        else:
            for _rid, ev in slot_cancel_pairs:
                ev.set()
            self._pause_controller.wake_all()
        if pending_timer is not None:
            pending_timer.cancel()
        self.close_sse_streams()
        self._stop_stats_sampler()
        self.stop_daemon()
        logging.getLogger("vibefab").removeHandler(self._log_handler)

    # ------------------------------------------------------------------
    # Live host & GPU telemetry
    # ------------------------------------------------------------------

    def get_system_stats(self, *, force: bool = False) -> dict[str, Any]:
        """Return latest host CPU, memory, thermal, disk, and GPU stats."""
        return self._system_stats.collect(
            force=force,
            min_interval_seconds=0.0 if force else 1.0,
        )

    def _ensure_stats_sampler_unlocked(self) -> None:
        if self._closed:
            return
        self._stats_stop.clear()
        if self._stats_thread is not None and self._stats_thread.is_alive():
            return
        self._stats_thread = threading.Thread(
            target=self._stats_sampler_loop,
            name="vibefab-system-stats",
            daemon=True,
        )
        self._stats_thread.start()

    def _stop_stats_sampler(self) -> None:
        self._stats_stop.set()
        with self._lock:
            thread = self._stats_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)

    def _stats_sampler_loop(self) -> None:
        while True:
            self._stats_stop.wait(self._stats_interval_seconds)
            with self._lock:
                daemon_running = bool(self._daemon_state.get("running"))
                keep_alive = bool(self._subscribers or daemon_running)
                if self._closed or not keep_alive:
                    self._stats_thread = None
                    return
                if self._stats_stop.is_set():
                    self._stats_stop.clear()
            try:
                stats = self._system_stats.collect(force=True)
                if daemon_running:
                    self._hw_controller.record_snapshot(stats)
                self.broadcast(
                    {
                        "type": "system_stats",
                        "stats": stats,
                        "active_run_ids": self.get_active_run_ids(),
                    }
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("System stats collection failed: %s", exc)

    # ------------------------------------------------------------------
    # Pub/sub & logging
    # ------------------------------------------------------------------

    def get_active_run_ids(self) -> list[str]:
        """Return the authoritative list of currently active run IDs."""
        with self._lock:
            return list(self._active_runs.keys())

    def subscribe(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=250)
        with self._lock:
            self._subscribers.append((loop, queue))
            self._ensure_stats_sampler_unlocked()
        return loop, queue

    def unsubscribe(
        self, sub: tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]
    ) -> None:
        _, queue = sub
        with self._lock:
            if sub in self._subscribers:
                self._subscribers.remove(sub)
            self._overflowed_subscribers.discard(id(queue))
            if not self._subscribers and not self._daemon_state.get("running"):
                self._stats_stop.set()

    def consume_subscriber_overflow(
        self, sub: tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]
    ) -> bool:
        """Return True (and clear the flag) if this SSE subscriber dropped events under backpressure."""
        _, queue = sub
        qid = id(queue)
        with self._lock:
            if qid in self._overflowed_subscribers:
                self._overflowed_subscribers.remove(qid)
                return True
            return False

    def broadcast(self, event: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            if loop.is_closed():
                continue

            def _put(q: asyncio.Queue[dict[str, Any]] = queue, ev: dict[str, Any] = event) -> None:
                if _enqueue_sse_event(q, ev):
                    with self._lock:
                        self._overflowed_subscribers.add(id(q))

            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_put)

    def push_log(
        self,
        *,
        level: str,
        logger_name: str,
        message: str,
        run_id: str | None = None,
        issue_number: int | None = None,
    ) -> None:
        ctx = get_current_run_context()
        with self._lock:
            eff_run_id = run_id or ctx.run_id
            if eff_run_id is None and len(self._active_runs) == 1:
                eff_run_id = next(iter(self._active_runs.keys()))
            eff_issue = issue_number if issue_number is not None else ctx.issue_number
            if eff_issue is None and eff_run_id and eff_run_id in self._active_runs:
                raw_num = self._active_runs[eff_run_id].get("issue_number")
                if isinstance(raw_num, int):
                    eff_issue = raw_num
            entry = {
                "type": "log",
                "timestamp": datetime.now(UTC).isoformat(),
                "level": level,
                "logger": logger_name,
                "message": message,
                "run_id": eff_run_id,
                "issue_number": eff_issue,
            }
            self._logs.append(entry)
        self.broadcast(entry)

    # ------------------------------------------------------------------
    # Pipeline event handling
    # ------------------------------------------------------------------

    def _init_active_run_unlocked(self, event: dict[str, Any], ts: str) -> dict[str, Any]:
        self._in_flight_tier = "local"
        self._in_flight_uncached = 0
        self._committed_gen_seconds = 0.0
        self._committed_comp_tokens = 0
        active: dict[str, Any] = {
            "run_id": event.get("run_id", ""),
            "issue_number": event.get("issue_number"),
            "issue_title": event.get("issue_title", ""),
            "branch_name": event.get("branch_name", ""),
            "is_rework": bool(event.get("is_rework", False)),
            "is_standalone_uat": bool(event.get("is_standalone_uat", False)),
            "existing_pr_number": event.get("existing_pr_number"),
            "split_from": _parse_split_from_value(event.get("split_from")),
            "is_parent_acceptance_followup": bool(
                event.get("is_parent_acceptance_followup", False)
            ),
            "prior_run_count": max(0, int(event.get("prior_run_count") or 0)),
            "rework_source": str(event.get("rework_source") or ""),
            "rework_reason_summary": str(event.get("rework_reason_summary") or ""),
            "rework_reason_detail": str(event.get("rework_reason_detail") or ""),
            "parent_accept_issue_number": None,
            "parent_accept_issue_title": "",
            "profile": event.get("profile") or self.config.active_profile,
            "sandbox_backend": str(event.get("sandbox_backend") or ""),
            "sandbox_services": list(event.get("sandbox_services") or []),
            "current_stage": "workspace_prep" if event.get("type") == "workspace_prep" else "init",
            "current_phase": "workspace_prep" if event.get("type") == "workspace_prep" else "init",
            "current_action": event.get("message") or "Starting run...",
            "current_step": 0,
            "max_steps": 0,
            "active_model": "",
            "active_tier": "local",
            "fallback_reason": "",
            "rework_cycles": 0,
            "dev_retry_cycles": 0,
            "stagnant_cycles": 0,
            "max_rework_cycles": event.get(
                "max_rework_cycles", self.config.guardrails.max_rework_cycles
            ),
            "max_stagnant_cycles": event.get(
                "max_stagnant_cycles", self.config.guardrails.max_stagnant_cycles
            ),
            "max_wall_time_seconds": event.get(
                "max_wall_time_seconds", self.config.guardrails.max_wall_time_seconds
            ),
            "max_tokens": event.get(
                "max_tokens", self.config.guardrails.max_tokens_per_issue
            ),
            "max_cost_usd": event.get(
                "max_cost_usd", self.config.guardrails.max_cost_usd_per_issue
            ),
            "usage": {
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "estimated_cost_usd": 0.0,
            },
            "throughput": {
                "current_tps": 0.0,
                "last_tps": 0.0,
                "avg_tps": 0.0,
                "max_tps": 0.0,
                "streaming_state": "idle",
                "generation_seconds": 0.0,
                "timed_completion_tokens": 0,
                "samples": 0,
                "recent_points": [],
            },
            "provenance": compute_run_provenance([]),
            "started_at": ts,
            "stage_started_at": ts,
            "action_started_at": ts,
            "last_activity_at": ts,
            "dev_commands": [],
            "qa_commands": [],
            "build_steps": [],
            "active_build_step": None,
            "integrity_guard": None,
            "review_routing": None,
            "router_decisions": {"plan": None, "pre_build": None, "pre_merge": None},
            "activities": [],
            "stages": [],
            "skipped_stages": {},
            "rework_events": [],
            "iteration_summary": "",
            "paused": False,
            "pause_requested": False,
            "paused_at": None,
            "paused_reason": "",
            "paused_stage": "",
            "paused_detail": "",
            "total_paused_seconds": 0.0,
        }
        active["iteration_summary"] = build_iteration_summary(active)
        return active

    def _hydrate_last_run_summary(self, summary: RunSummary) -> dict[str, Any]:
        last_dict: dict[str, Any] = summary.model_dump()
        role_events = self.audit.get_role_events(summary.run_id)
        last_dict["provenance"] = compute_run_provenance(role_events)
        skipped = _infer_last_run_skipped_stages(last_dict, role_events)
        if skipped:
            last_dict["skipped_stages"] = skipped
        return last_dict

    def _recompute_active_provenance_unlocked(self) -> None:
        if self._active_run is None:
            return
        stage_events: list[dict[str, Any]] = []
        for s in self._active_run.get("stages") or []:
            u = s.get("usage") if isinstance(s.get("usage"), dict) else {}
            stage_events.append(
                {
                    "role": s.get("role") or s.get("stage") or "",
                    "model": s.get("model") or "",
                    "prompt_tokens": u.get("prompt_tokens", 0),
                    "cached_tokens": u.get("cached_tokens", 0),
                    "completion_tokens": u.get("completion_tokens", 0),
                    "estimated_cost_usd": u.get("estimated_cost_usd", 0.0),
                    "summary": s.get("summary") or "",
                }
            )
        prov = compute_run_provenance(stage_events)
        if self._in_flight_uncached > 0:
            if self._in_flight_tier == "frontier":
                prov["frontier_uncached_tokens"] += self._in_flight_uncached
            elif self._in_flight_tier == "local":
                prov["local_uncached_tokens"] += self._in_flight_uncached
            total_u = prov["local_uncached_tokens"] + prov["frontier_uncached_tokens"]
            if total_u > 0:
                prov["frontier_share_pct"] = round(
                    (prov["frontier_uncached_tokens"] / total_u) * 100.0, 1
                )
                prov["local_share_pct"] = round(100.0 - prov["frontier_share_pct"], 1)
        if self._active_run.get("current_stage") == "fallback_unblock" or self._active_run.get(
            "fallback_reason"
        ):
            prov["used_fallback_unblock"] = True
            prov["badge"] = "frontier_unblocked"
            active_model = str(self._active_run.get("active_model") or "").strip()
            if (
                self._active_run.get("active_tier") == "frontier"
                and active_model
                and active_model not in prov["frontier_models"]
            ):
                prov["frontier_models"].append(active_model)
        elif self._active_run.get("current_stage") == "adversarial_security":
            prov["used_adversarial_security"] = True
            if prov["badge"] == "local_only":
                prov["badge"] = "frontier_security_audited"
            active_model = str(self._active_run.get("active_model") or "").strip()
            if (
                self._active_run.get("active_tier") == "frontier"
                and active_model
                and active_model not in prov["frontier_models"]
            ):
                prov["frontier_models"].append(active_model)
        self._active_run["provenance"] = prov

    def _append_activity_unlocked(self, item: dict[str, Any]) -> None:
        if self._active_run is None:
            return
        activities: list[dict[str, Any]] = self._active_run["activities"]
        activities.append(item)
        if len(activities) > 45:
            del activities[:-45]

    def _resolve_event_run_id_unlocked(self, event: dict[str, Any]) -> str:
        rid = str(event.get("run_id") or "").strip()
        if rid:
            return rid
        summary = event.get("summary")
        if isinstance(summary, dict) and summary.get("run_id"):
            return str(summary["run_id"]).strip()
        issue_num = event.get("issue_number")
        if isinstance(issue_num, int):
            for candidate_rid, run_obj in self._active_runs.items():
                if run_obj.get("issue_number") == issue_num:
                    return candidate_rid
        ctx = get_current_run_context()
        if ctx.run_id:
            return ctx.run_id
        if len(self._active_runs) == 1:
            return next(iter(self._active_runs.keys()))
        return ""

    @staticmethod
    def _snapshot_active_run_unlocked(run_obj: dict[str, Any]) -> dict[str, Any]:
        run_obj["iteration_summary"] = build_iteration_summary(run_obj)
        tp_raw = run_obj.get("throughput") or {}
        rd_raw = run_obj.get("router_decisions")
        return {
            **run_obj,
            "usage": dict(run_obj.get("usage") or {}),
            "throughput": {
                **tp_raw,
                "recent_points": list(tp_raw.get("recent_points") or []),
            },
            "provenance": dict(run_obj.get("provenance") or {}),
            "router_decisions": (
                dict(rd_raw)
                if isinstance(rd_raw, dict)
                else {"plan": None, "pre_build": None, "pre_merge": None}
            ),
            "dev_commands": list(run_obj.get("dev_commands") or []),
            "qa_commands": list(run_obj.get("qa_commands") or []),
            "activities": list(run_obj.get("activities") or []),
            "stages": list(run_obj.get("stages") or []),
            "skipped_stages": dict(run_obj.get("skipped_stages") or {}),
            "rework_events": list(run_obj.get("rework_events") or []),
        }

    def get_in_flight_issues(self) -> set[int]:
        """Return issue numbers currently running or reserved across all active worker slots."""
        with self._lock:
            result: set[int] = set()
            for slot in self._active_worker_slots.values():
                if isinstance(slot.get("issue_number"), int):
                    result.add(int(slot["issue_number"]))
            for run_obj in self._active_runs.values():
                if isinstance(run_obj.get("issue_number"), int):
                    result.add(int(run_obj["issue_number"]))
            return result

    def _active_worker_snapshots_unlocked(self) -> list[ActiveWorkerSnapshot]:
        snapshots: list[ActiveWorkerSnapshot] = []
        seen_runs: set[str] = set()
        for rid, run_obj in self._active_runs.items():
            issue_num = run_obj.get("issue_number")
            if not isinstance(issue_num, int):
                continue
            seen_runs.add(rid)
            snapshots.append(
                ActiveWorkerSnapshot(
                    run_id=rid,
                    issue_number=issue_num,
                    current_stage=str(run_obj.get("current_stage") or "starting"),
                    active_tier=(
                        str(run_obj["active_tier"])
                        if run_obj.get("active_tier") is not None
                        else None
                    ),
                )
            )
        for slot_id, slot in self._active_worker_slots.items():
            rid = str(slot.get("run_id") or "")
            if rid and rid in seen_runs:
                continue
            issue_num = slot.get("issue_number")
            snapshots.append(
                ActiveWorkerSnapshot(
                    run_id=rid or slot_id,
                    issue_number=int(issue_num) if isinstance(issue_num, int) else 0,
                    current_stage=str(slot.get("initial_stage") or "workspace_prep"),
                    active_tier=(
                        str(slot["initial_tier"])
                        if slot.get("initial_tier") is not None
                        else None
                    ),
                )
            )
        return snapshots

    def handle_pipeline_event(self, event: dict[str, Any]) -> None:
        ev_type = event.get("type", "")
        ts = str(event.get("timestamp") or datetime.now(UTC).isoformat())
        active_snapshot: dict[str, Any] | None = None
        enriched_summary: dict[str, Any] | None = None
        effective_run_id = ""
        active_runs_count = 0

        with self._lock:
            target_run_id = self._resolve_event_run_id_unlocked(event)
            self._active_run = self._active_runs.get(target_run_id) if target_run_id else None
            metrics = self._run_metrics.get(target_run_id) if target_run_id else None
            if metrics is not None:
                self._in_flight_tier = str(metrics.get("in_flight_tier") or "local")
                self._in_flight_uncached = int(metrics.get("in_flight_uncached") or 0)
                self._committed_gen_seconds = float(metrics.get("committed_gen_seconds") or 0.0)
                self._committed_comp_tokens = int(metrics.get("committed_comp_tokens") or 0)
            else:
                self._in_flight_tier = "local"
                self._in_flight_uncached = 0
                self._committed_gen_seconds = 0.0
                self._committed_comp_tokens = 0

            if ev_type == "workspace_prep":
                if self._active_run is None or self._active_run.get("run_id") != event.get("run_id"):
                    self._active_run = self._init_active_run_unlocked(event, ts)
                if event.get("sandbox_backend"):
                    self._active_run["sandbox_backend"] = str(event["sandbox_backend"])
                if "sandbox_services" in event:
                    self._active_run["sandbox_services"] = list(event.get("sandbox_services") or [])
                if event.get("existing_pr_number") is not None:
                    self._active_run["existing_pr_number"] = event.get("existing_pr_number")
                if event.get("split_from") is not None:
                    self._active_run["split_from"] = _parse_split_from_value(
                        event.get("split_from")
                    )
                if "is_parent_acceptance_followup" in event:
                    self._active_run["is_parent_acceptance_followup"] = bool(
                        event.get("is_parent_acceptance_followup")
                    )
                if "is_standalone_uat" in event:
                    self._active_run["is_standalone_uat"] = bool(event.get("is_standalone_uat"))
                if event.get("prior_run_count") is not None:
                    self._active_run["prior_run_count"] = max(
                        0, int(event.get("prior_run_count") or 0)
                    )
                self._active_run["current_stage"] = "workspace_prep"
                self._active_run["current_phase"] = str(event.get("phase") or "workspace_prep")
                self._active_run["current_action"] = str(
                    event.get("message") or "Preparing workspace..."
                )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "prep",
                        "role": "workspace",
                        "label": str(event.get("phase") or "workspace_prep").replace("_", " "),
                        "detail": str(event.get("message") or ""),
                        "status": "ok" if event.get("phase") == "workspace_ready" else "running",
                        "timestamp": ts,
                    }
                )
                self._invalidate_board_cache_unlocked()

            elif ev_type == "run_started":
                if self._active_run is not None and self._active_run.get("run_id") == event.get("run_id"):
                    # Preserve workspace_prep activities from the same run_id.
                    if event.get("sandbox_backend"):
                        self._active_run["sandbox_backend"] = str(event["sandbox_backend"])
                    if "sandbox_services" in event:
                        self._active_run["sandbox_services"] = list(
                            event.get("sandbox_services") or []
                        )
                    if event.get("existing_pr_number") is not None:
                        self._active_run["existing_pr_number"] = event.get("existing_pr_number")
                    if event.get("split_from") is not None:
                        self._active_run["split_from"] = _parse_split_from_value(
                            event.get("split_from")
                        )
                    if "is_parent_acceptance_followup" in event:
                        self._active_run["is_parent_acceptance_followup"] = bool(
                            event.get("is_parent_acceptance_followup")
                        )
                    if "is_standalone_uat" in event:
                        self._active_run["is_standalone_uat"] = bool(event.get("is_standalone_uat"))
                    if event.get("prior_run_count") is not None:
                        self._active_run["prior_run_count"] = max(
                            0, int(event.get("prior_run_count") or 0)
                        )
                    if event.get("rework_source"):
                        self._active_run["rework_source"] = str(
                            event.get("rework_source") or ""
                        )
                    if event.get("rework_reason_summary"):
                        self._active_run["rework_reason_summary"] = str(
                            event.get("rework_reason_summary") or ""
                        )
                    if event.get("rework_reason_detail"):
                        self._active_run["rework_reason_detail"] = str(
                            event.get("rework_reason_detail") or ""
                        )
                    self._active_run["current_stage"] = "init"
                    self._active_run["current_phase"] = "starting"
                    self._active_run["current_action"] = "Starting pipeline..."
                    self._active_run["action_started_at"] = ts
                    self._active_run["last_activity_at"] = ts
                else:
                    self._active_run = self._init_active_run_unlocked(event, ts)
                self._invalidate_board_cache_unlocked()

            elif ev_type == "stage_started" and self._active_run is not None:
                stage = str(event.get("stage") or "init")
                self._in_flight_uncached = 0
                stage_tier, _ = classify_role_event(stage, "")
                self._in_flight_tier = stage_tier
                self._active_run["current_stage"] = stage
                self._active_run["active_tier"] = stage_tier
                self._active_run["current_phase"] = (
                    "fallback_unblock_running"
                    if stage == "fallback_unblock"
                    else "stage_starting"
                )
                self._active_run["current_action"] = (
                    "Starting Frontier assist..."
                    if stage == "fallback_unblock"
                    else f"Starting {stage.replace('_', ' ')}..."
                )
                self._active_run["current_step"] = 0
                self._active_run["max_steps"] = 0
                self._active_run["stage_started_at"] = ts
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                if stage in {"build", "developer", "fallback_unblock"}:
                    self._active_run["dev_commands"] = []
                    self._active_run["qa_commands"] = []
                elif stage in {"test", "qa_gate", "qa_tester"}:
                    self._active_run["qa_commands"] = []
                skipped_map = self._active_run.setdefault("skipped_stages", {})
                norm_stage = _normalize_pipeline_stage_key(stage)
                skipped_map.pop(norm_stage, None)
                if norm_stage in {"build", "test"}:
                    skipped_map.pop("review", None)
                    skipped_map.pop("accept", None)
                if "rework_cycles" in event:
                    self._active_run["rework_cycles"] = event["rework_cycles"]
                if isinstance(event.get("usage"), dict):
                    self._active_run["usage"] = event["usage"]
                tp = self._active_run["throughput"]
                tp["streaming_state"] = "idle"
                tp["current_tps"] = 0.0
                self._recompute_active_provenance_unlocked()

            elif ev_type == "step_started" and self._active_run is not None:
                step = int(event.get("step") or 0)
                max_steps = int(event.get("max_steps") or 0)
                model = str(event.get("model") or "")
                role = str(event.get("role") or self._active_run.get("current_stage") or "")
                step_tier, _ = classify_role_event(role, model)
                self._in_flight_tier = step_tier
                is_final = bool(event.get("is_final_turn"))
                self._active_run["current_step"] = step
                self._active_run["max_steps"] = max_steps
                self._active_run["active_model"] = model
                self._active_run["active_tier"] = step_tier
                self._active_run["current_phase"] = "llm_thinking"
                self._active_run["current_action"] = (
                    f"Waiting on {model} (final response {step}/{max_steps})..."
                    if is_final
                    else f"Waiting on {model} (step {step}/{max_steps})..."
                )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                tp = self._active_run["throughput"]
                tp["streaming_state"] = "prefill"
                tp["current_tps"] = 0.0

            elif ev_type == "token_rate" and self._active_run is not None:
                live_tps = round(max(0.0, float(event.get("tokens_per_second") or 0.0)), 2)
                streamed_tokens = max(0, int(event.get("streamed_tokens") or 0))
                gen_secs = max(0.0, float(event.get("generation_seconds") or 0.0))
                tp = self._active_run["throughput"]
                tp["streaming_state"] = "generating"
                tp["current_tps"] = live_tps
                if live_tps > 0:
                    tp["last_tps"] = live_tps
                total_comp = self._committed_comp_tokens + streamed_tokens
                total_gen = self._committed_gen_seconds + gen_secs
                if total_gen > 0 and total_comp > 0:
                    tp["avg_tps"] = round(total_comp / total_gen, 2)
                raw_tp = event.get("throughput")
                if isinstance(raw_tp, dict):
                    reported_max = float(raw_tp.get("max_tokens_per_second") or 0.0)
                    if 0 < reported_max <= 2500.0 and reported_max > tp["max_tps"]:
                        tp["max_tps"] = round(reported_max, 2)
                if (
                    streamed_tokens >= 8
                    and gen_secs >= 0.5
                    and live_tps <= 2500.0
                    and live_tps > tp["max_tps"]
                ):
                    tp["max_tps"] = live_tps
                if live_tps > 0:
                    pts: list[float] = tp["recent_points"]
                    pts.append(live_tps)
                    if len(pts) > 30:
                        del pts[:-30]
                self._active_run["last_activity_at"] = ts

            elif ev_type == "step_completed" and self._active_run is not None:
                step = int(event.get("step") or 0)
                max_steps = int(event.get("max_steps") or 0)
                elapsed = float(event.get("elapsed_seconds") or 0.0)
                tc_count = int(event.get("tool_call_count") or 0)
                raw_step_usage = event.get("usage")
                step_usage: dict[str, Any] = (
                    raw_step_usage if isinstance(raw_step_usage, dict) else {}
                )
                step_tokens = int(step_usage.get("prompt_tokens", 0)) + int(
                    step_usage.get("completion_tokens", 0)
                )
                step_comp_tokens = max(0, int(step_usage.get("completion_tokens", 0) or 0))
                gen_secs = float(event.get("generation_seconds") or 0.0)
                if gen_secs <= 0:
                    gen_secs = elapsed
                step_tps = float(event.get("tokens_per_second") or 0.0)
                if step_tps <= 0 and step_comp_tokens > 0 and gen_secs > 0:
                    step_tps = round(step_comp_tokens / gen_secs, 2)

                tp = self._active_run["throughput"]
                raw_tp = event.get("throughput")
                if isinstance(raw_tp, dict) and int(raw_tp.get("samples") or 0) > 0:
                    self._committed_gen_seconds = float(raw_tp.get("generation_seconds") or 0.0)
                    self._committed_comp_tokens = int(
                        raw_tp.get("timed_completion_tokens") or 0
                    )
                    tp["avg_tps"] = round(float(raw_tp.get("avg_tokens_per_second") or 0.0), 2)
                    reported_max = float(raw_tp.get("max_tokens_per_second") or 0.0)
                    candidate_step_tps = (
                        step_tps
                        if gen_secs >= 0.25 and step_comp_tokens >= 8 and step_tps <= 2500.0
                        else 0.0
                    )
                    tp["max_tps"] = round(
                        max(
                            float(tp.get("max_tps") or 0.0),
                            reported_max if reported_max <= 2500.0 else 0.0,
                            candidate_step_tps,
                        ),
                        2,
                    )
                    tp["generation_seconds"] = round(self._committed_gen_seconds, 2)
                    tp["timed_completion_tokens"] = self._committed_comp_tokens
                    tp["samples"] = int(raw_tp.get("samples") or 0)
                elif step_comp_tokens > 0 and gen_secs > 0:
                    self._committed_comp_tokens += step_comp_tokens
                    self._committed_gen_seconds += gen_secs
                    tp["samples"] = int(tp.get("samples") or 0) + 1
                    tp["generation_seconds"] = round(self._committed_gen_seconds, 2)
                    tp["timed_completion_tokens"] = self._committed_comp_tokens
                    tp["avg_tps"] = round(
                        self._committed_comp_tokens / self._committed_gen_seconds, 2
                    )
                    if step_tps > tp["max_tps"]:
                        tp["max_tps"] = round(step_tps, 2)
                tp["streaming_state"] = "idle"
                if step_tps > 0:
                    tp["last_tps"] = round(step_tps, 2)
                    pts = tp["recent_points"]
                    pts.append(round(step_tps, 2))
                    if len(pts) > 30:
                        del pts[:-30]
                tp["current_tps"] = 0.0 if tc_count > 0 else round(step_tps, 2)

                self._in_flight_uncached += event_uncached_tokens(step_usage)
                if isinstance(event.get("total_usage"), dict):
                    self._active_run["usage"] = event["total_usage"]
                self._recompute_active_provenance_unlocked()
                self._active_run["last_activity_at"] = ts
                self._active_run["action_started_at"] = ts
                call_word = "call" if tc_count == 1 else "calls"
                if tc_count > 0:
                    self._active_run["current_phase"] = "tool_dispatch"
                    self._active_run["current_action"] = (
                        f"Running {tc_count} tool {call_word} ({elapsed:.1f}s)"
                    )
                else:
                    self._active_run["current_phase"] = "parsing_output"
                    self._active_run["current_action"] = (
                        f"Processing response ({elapsed:.1f}s)"
                    )
                self._append_activity_unlocked(
                    {
                        "kind": "repair" if event.get("is_json_repair") else "llm",
                        "role": str(event.get("role") or ""),
                        "label": (
                            "Format retry response"
                            if event.get("is_json_repair")
                            else f"Model step {step}/{max_steps}"
                        ),
                        "detail": (
                            f"{tc_count} tool {call_word}"
                            if tc_count > 0
                            else "Final response"
                        ),
                        "status": "ok",
                        "elapsed_seconds": elapsed,
                        "tokens": step_tokens,
                        "tokens_per_second": round(step_tps, 1) if step_tps > 0 else None,
                        "timestamp": ts,
                    }
                )

            elif ev_type == "tool_started" and self._active_run is not None:
                tool_name = str(event.get("tool") or "")
                args_preview = str(event.get("args_preview") or "")
                idx = int(event.get("index") or 1)
                total = int(event.get("total_in_step") or 1)
                self._active_run["current_phase"] = "tool_running"
                suffix = f" ({idx}/{total})" if total > 1 else ""
                preview = f" {args_preview}" if args_preview else ""
                self._active_run["current_action"] = f"Running {tool_name}{preview}{suffix}"
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                tp = self._active_run["throughput"]
                tp["streaming_state"] = "idle"
                tp["current_tps"] = 0.0

            elif ev_type == "tool_completed" and self._active_run is not None:
                tool_name = str(event.get("tool") or "")
                args_preview = str(event.get("args_preview") or "")
                elapsed = float(event.get("elapsed_seconds") or 0.0)
                ok = bool(event.get("ok", True))
                loop_warn = bool(event.get("loop_warning")) or bool(event.get("blocked_loop"))
                self._active_run["last_activity_at"] = ts
                self._active_run["action_started_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "tool",
                        "role": str(event.get("role") or ""),
                        "label": f"{tool_name}({args_preview})" if args_preview else tool_name,
                        "detail": (
                            "Stopped repeated tool call"
                            if event.get("blocked_loop")
                            else str(event.get("output_preview") or "")
                        ),
                        "status": "warn" if loop_warn else ("ok" if ok else "error"),
                        "elapsed_seconds": elapsed,
                        "timestamp": ts,
                    }
                )

            elif ev_type == "llm_retry" and self._active_run is not None:
                attempt = int(event.get("attempt") or 1)
                max_attempts = int(event.get("max_attempts") or 1)
                step = int(event.get("step") or self._active_run.get("current_step") or 0)
                max_steps = int(event.get("max_steps") or self._active_run.get("max_steps") or 0)
                reason = str(event.get("reason") or "Transient API error")
                self._active_run["current_phase"] = "llm_retry"
                self._active_run["current_action"] = (
                    f"Retrying after transient API error (attempt {attempt + 1}/{max_attempts})..."
                )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "repair",
                        "role": str(event.get("role") or ""),
                        "label": f"Transient API retry ({attempt}/{max_attempts - 1}) on step {step}/{max_steps}",
                        "detail": reason[:200],
                        "status": "warn",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "json_repair_started" and self._active_run is not None:
                attempt = int(event.get("attempt") or 1)
                max_attempts = int(event.get("max_attempts") or 1)
                self._active_run["current_phase"] = "json_repair"
                self._active_run["current_action"] = (
                    f"Fixing response format (retry {attempt}/{max_attempts})..."
                )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "repair",
                        "role": str(event.get("role") or ""),
                        "label": f"Response format retry {attempt}/{max_attempts}",
                        "detail": str(event.get("error") or ""),
                        "status": "warn",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "budget_updated" and self._active_run is not None:
                raw_max_tokens = event.get("max_tokens")
                if raw_max_tokens is not None:
                    new_max = int(raw_max_tokens)
                    self._active_run["max_tokens"] = new_max
                    self._active_run["last_activity_at"] = ts
                    step_count = int(event.get("build_step_count") or 1)
                    base_max = int(
                        event.get("base_max_tokens")
                        or self.config.guardrails.max_tokens_per_issue
                    )
                    self._append_activity_unlocked(
                        {
                            "kind": "stage",
                            "role": "router",
                            "label": f"Scaled token budget to {new_max:,} ({step_count} build steps)",
                            "detail": f"base={base_max:,}",
                            "status": "ok",
                            "timestamp": ts,
                        }
                    )

            elif ev_type == "build_step_resumed" and self._active_run is not None:
                raw_max_tokens = event.get("max_tokens")
                if raw_max_tokens is not None:
                    self._active_run["max_tokens"] = int(raw_max_tokens)
                steps_snap = event.get("build_steps")
                if isinstance(steps_snap, list):
                    self._active_run["build_steps"] = [
                        dict(item) for item in steps_snap if isinstance(item, dict)
                    ]
                resume_msg = str(event.get("message") or "Resumed checkpointed build steps")
                self._active_run["current_stage"] = "build"
                self._active_run["current_action"] = resume_msg
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "stage",
                        "role": "build",
                        "label": resume_msg,
                        "detail": ", ".join(str(x) for x in (event.get("completed_step_ids") or [])),
                        "status": "ok",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "build_step_started" and self._active_run is not None:
                step_idx = int(event.get("step_index") or 1)
                total_steps = int(event.get("total_steps") or 1)
                step_title = str(event.get("title") or event.get("step_id") or f"Step {step_idx}")
                step_id = str(event.get("step_id") or f"step-{step_idx}")
                retry_cycle = int(event.get("retry_cycle") or 0)
                raw_max_tokens = event.get("max_tokens")
                if raw_max_tokens is not None:
                    self._active_run["max_tokens"] = int(raw_max_tokens)
                action_text = str(
                    event.get("current_action")
                    or f"Build step {step_idx}/{total_steps}: {step_title}"
                )
                steps_snap = event.get("build_steps")
                if isinstance(steps_snap, list):
                    self._active_run["build_steps"] = [
                        dict(item) for item in steps_snap if isinstance(item, dict)
                    ]
                self._active_run["active_build_step"] = {
                    "step_id": step_id,
                    "step_index": step_idx,
                    "total_steps": total_steps,
                    "title": step_title,
                    "status": "active",
                    "retry_cycle": retry_cycle,
                }
                self._active_run["current_stage"] = "build"
                self._active_run["current_phase"] = "build_step"
                self._active_run["current_action"] = action_text
                self._active_run["dev_commands"] = []
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "stage",
                        "role": "build",
                        "label": f"Build step {step_idx}/{total_steps}: {step_title}",
                        "detail": (
                            f"{step_id} (retry {retry_cycle})"
                            if retry_cycle > 0
                            else step_id
                        ),
                        "status": "running",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "build_step_completed" and self._active_run is not None:
                step_idx = int(event.get("step_index") or 1)
                total_steps = int(event.get("total_steps") or 1)
                step_title = str(event.get("title") or event.get("step_id") or f"Step {step_idx}")
                step_id = str(event.get("step_id") or f"step-{step_idx}")
                step_status = str(event.get("status") or "completed")
                checkpoint_committed = bool(event.get("checkpoint_committed", False))
                action_text = str(
                    event.get("current_action")
                    or f"Step {step_idx}/{total_steps} {step_status}: {step_title}"
                )
                steps_snap = event.get("build_steps")
                if isinstance(steps_snap, list):
                    self._active_run["build_steps"] = [
                        dict(item) for item in steps_snap if isinstance(item, dict)
                    ]
                self._active_run["active_build_step"] = {
                    "step_id": step_id,
                    "step_index": step_idx,
                    "total_steps": total_steps,
                    "title": step_title,
                    "status": step_status,
                }
                self._active_run["current_action"] = action_text
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                detail_note = (
                    "checkpointed on branch"
                    if step_status == "completed" and checkpoint_committed
                    else (
                        "passed locally"
                        if step_status == "completed"
                        else "; ".join(str(f) for f in (event.get("failures") or [])[:2])
                    )
                )
                self._append_activity_unlocked(
                    {
                        "kind": "stage",
                        "role": "build",
                        "label": f"Step {step_idx}/{total_steps} {step_status}: {step_title}",
                        "detail": detail_note,
                        "status": "ok" if step_status == "completed" else "error",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "dev_command_started" and self._active_run is not None:
                name = str(event.get("name") or "")
                cmd = str(event.get("command") or "")
                idx = int(event.get("index") or 1)
                total = int(event.get("total") or 1)
                if idx == 1:
                    self._active_run["dev_commands"] = []
                self._active_run["current_phase"] = "dev_command"
                self._active_run["current_action"] = f"Local check {idx}/{total}: {name} ({cmd})"
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                tp = self._active_run["throughput"]
                tp["streaming_state"] = "idle"
                tp["current_tps"] = 0.0
                self._active_run["dev_commands"].append(
                    {
                        "name": name,
                        "command": cmd,
                        "status": "running",
                        "exit_code": None,
                        "duration_seconds": None,
                    }
                )

            elif ev_type == "dev_command_completed" and self._active_run is not None:
                name = str(event.get("name") or "")
                cmd = str(event.get("command") or "")
                passed = bool(event.get("passed", False))
                exit_code = int(event.get("exit_code") or 0)
                duration = float(event.get("duration_seconds") or 0.0)
                hygiene_warnings = list(event.get("hygiene_warnings") or [])
                slow_tests = list(event.get("slow_tests") or [])
                self._active_run["last_activity_at"] = ts
                self._active_run["action_started_at"] = ts
                updated = False
                for dcmd in reversed(self._active_run["dev_commands"]):
                    if dcmd["name"] == name and dcmd["status"] == "running":
                        dcmd["status"] = "passed" if passed else "failed"
                        dcmd["exit_code"] = exit_code
                        dcmd["duration_seconds"] = duration
                        dcmd["hygiene_warnings"] = hygiene_warnings
                        dcmd["slow_tests"] = slow_tests
                        updated = True
                        break
                if not updated:
                    self._active_run["dev_commands"].append(
                        {
                            "name": name,
                            "command": cmd,
                            "status": "passed" if passed else "failed",
                            "exit_code": exit_code,
                            "duration_seconds": duration,
                            "hygiene_warnings": hygiene_warnings,
                            "slow_tests": slow_tests,
                        }
                    )
                detail_text = f"exit {exit_code}" + (
                    f" · {len(hygiene_warnings)} hygiene warning(s)"
                    if hygiene_warnings
                    else ""
                )
                self._append_activity_unlocked(
                    {
                        "kind": "check",
                        "role": str(event.get("role") or self._active_run.get("current_stage") or "build"),
                        "label": f"Local {name} ({cmd})",
                        "detail": detail_text,
                        "status": (
                            "error"
                            if not passed
                            else ("warn" if hygiene_warnings else "ok")
                        ),
                        "elapsed_seconds": duration,
                        "timestamp": ts,
                    }
                )

            elif ev_type == "dev_verification_failed" and self._active_run is not None:
                attempt = int(event.get("attempt") or 1)
                same_streak = int(event.get("same_failure_streak") or 1)
                max_streak = int(event.get("max_same_failure_streak") or 0)
                stagnant = bool(event.get("stagnant", False))
                failures = list(event.get("failures") or [])
                self._active_run["current_phase"] = "dev_fixing"
                if stagnant and max_streak > 0:
                    self._active_run["current_action"] = (
                        f"Same check failed {same_streak}/{max_streak} times — "
                        "retrying fresh..."
                    )
                else:
                    self._active_run["current_action"] = (
                        f"Local check #{attempt} failed — fixing..."
                    )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "check",
                        "role": "build",
                        "label": (
                            f"Local check #{attempt} repeated ({same_streak}/{max_streak})"
                            if stagnant and max_streak > 0
                            else f"Local check #{attempt} failed — fixing"
                        ),
                        "detail": "; ".join(str(f) for f in failures[:2]),
                        "status": "error" if stagnant else "warn",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "qa_command_started" and self._active_run is not None:
                name = str(event.get("name") or "")
                cmd = str(event.get("command") or "")
                idx = int(event.get("index") or 1)
                total = int(event.get("total") or 1)
                self._active_run["current_phase"] = "qa_command"
                self._active_run["current_step"] = idx
                self._active_run["max_steps"] = total
                self._active_run["current_action"] = f"Test check {idx}/{total}: {name} ({cmd})"
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                tp = self._active_run["throughput"]
                tp["streaming_state"] = "idle"
                tp["current_tps"] = 0.0
                self._active_run["qa_commands"].append(
                    {
                        "name": name,
                        "command": cmd,
                        "status": "running",
                        "exit_code": None,
                        "duration_seconds": None,
                        "hygiene_warnings": [],
                        "slow_tests": [],
                    }
                )

            elif ev_type == "qa_command_completed" and self._active_run is not None:
                name = str(event.get("name") or "")
                cmd = str(event.get("command") or "")
                passed = bool(event.get("passed", False))
                exit_code = int(event.get("exit_code") or 0)
                duration = float(event.get("duration_seconds") or 0.0)
                hygiene_warnings = list(event.get("hygiene_warnings") or [])
                slow_tests = list(event.get("slow_tests") or [])
                self._active_run["last_activity_at"] = ts
                self._active_run["action_started_at"] = ts
                updated = False
                for qcmd in reversed(self._active_run["qa_commands"]):
                    if qcmd["name"] == name and qcmd["status"] == "running":
                        qcmd["status"] = "passed" if passed else "failed"
                        qcmd["exit_code"] = exit_code
                        qcmd["duration_seconds"] = duration
                        qcmd["hygiene_warnings"] = hygiene_warnings
                        qcmd["slow_tests"] = slow_tests
                        updated = True
                        break
                if not updated:
                    self._active_run["qa_commands"].append(
                        {
                            "name": name,
                            "command": cmd,
                            "status": "passed" if passed else "failed",
                            "exit_code": exit_code,
                            "duration_seconds": duration,
                            "hygiene_warnings": hygiene_warnings,
                            "slow_tests": slow_tests,
                        }
                    )
                detail_text = f"exit {exit_code}" + (
                    f" · {len(hygiene_warnings)} hygiene warning(s)"
                    if hygiene_warnings
                    else ""
                )
                self._append_activity_unlocked(
                    {
                        "kind": "qa",
                        "role": "test",
                        "label": f"Test {name} ({cmd})",
                        "detail": detail_text,
                        "status": (
                            "error"
                            if not passed
                            else ("warn" if hygiene_warnings else "ok")
                        ),
                        "elapsed_seconds": duration,
                        "timestamp": ts,
                    }
                )

            elif ev_type == "integrity_guard_completed" and self._active_run is not None:
                passed = bool(event.get("passed", True))
                violations = list(event.get("violations") or [])
                summary = str(event.get("summary") or "")
                self._active_run["integrity_guard"] = {
                    "passed": passed,
                    "summary": summary,
                    "checked_files": list(event.get("checked_files") or []),
                    "conformance_files_checked": list(event.get("conformance_files_checked") or []),
                    "violations": violations,
                }
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "qa",
                        "role": "test",
                        "label": "Integrity guard (conformance & stubs)",
                        "detail": (
                            f"{len(violations)} blocking violation(s)"
                            if not passed
                            else summary or "Passed"
                        ),
                        "status": "ok" if passed else "error",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "review_routing" and self._active_run is not None:
                reviewers = list(event.get("reviewers") or [])
                protected = list(event.get("protected_paths_hit") or [])
                reasons = dict(event.get("reasons") or {})
                adv_required = bool(event.get("adversarial_security_required", False))
                adv_paths = list(event.get("adversarial_security_paths_hit") or [])
                adv_reasons = list(event.get("adversarial_security_reasons") or [])
                self._active_run["review_routing"] = {
                    "reviewers": reviewers,
                    "protected_paths_hit": protected,
                    "reasons": reasons,
                    "adversarial_security_required": adv_required,
                    "adversarial_security_paths_hit": adv_paths,
                    "adversarial_security_reasons": adv_reasons,
                }
                self._active_run["last_activity_at"] = ts
                file_count = len(event.get("touched_files") or [])
                file_word = "file" if file_count == 1 else "files"
                detail_str = (
                    f"Frontier adversarial security: {'; '.join(adv_reasons)}"
                    if adv_required
                    else (
                        f"Protected paths: {', '.join(protected)}"
                        if protected
                        else f"{file_count} {file_word} changed"
                    )
                )
                self._append_activity_unlocked(
                    {
                        "kind": "routing",
                        "role": "review",
                        "label": "Reviewers: "
                        + ", ".join(
                            reviewers + (["adversarial_security"] if adv_required else [])
                        ),
                        "detail": detail_str,
                        "status": "warn" if (protected or adv_required) else "ok",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "adversarial_security_started" and self._active_run is not None:
                provider = str(event.get("provider") or "")
                model = str(event.get("model") or "")
                effort = str(event.get("effort") or "")
                adv_sec_reasons = list(event.get("reasons") or [])
                model_label = (
                    f"{provider}/{model} ({effort})" if effort else f"{provider}/{model}"
                )
                self._in_flight_tier = "frontier"
                self._in_flight_uncached = 0
                self._active_run["current_stage"] = "adversarial_security"
                self._active_run["current_phase"] = "adversarial_security_running"
                self._active_run["active_tier"] = "frontier"
                self._active_run["active_model"] = model_label
                self._active_run["current_action"] = (
                    f"Running Frontier security audit ({model_label})..."
                )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._recompute_active_provenance_unlocked()
                self._append_activity_unlocked(
                    {
                        "kind": "frontier",
                        "role": "adversarial_security",
                        "label": f"Security audit ({model_label})",
                        "detail": "; ".join(str(r) for r in adv_sec_reasons)
                        or "Sensitive changes routed to Frontier security audit",
                        "status": "running",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "adversarial_security_fallback" and self._active_run is not None:
                provider = str(event.get("provider") or "")
                model = str(event.get("model") or "")
                err = str(event.get("error") or "")
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "frontier",
                        "role": "adversarial_security",
                        "label": f"Security audit fallback ({provider}/{model})",
                        "detail": f"Frontier provider unavailable; fell back to local security review ({err[:160]})",
                        "status": "warn",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "fallback_unblock_started" and self._active_run is not None:
                provider = str(event.get("provider") or "")
                model = str(event.get("model") or "")
                effort = str(event.get("effort") or "")
                reason = str(event.get("reason") or "")
                model_label = (
                    f"{provider}/{model} ({effort})" if effort else f"{provider}/{model}"
                )
                self._in_flight_tier = "frontier"
                self._in_flight_uncached = 0
                self._active_run["current_stage"] = "fallback_unblock"
                self._active_run["current_phase"] = "fallback_unblock_running"
                self._active_run["active_tier"] = "frontier"
                self._active_run["active_model"] = model_label
                self._active_run["fallback_reason"] = reason
                self._active_run["current_action"] = (
                    f"Frontier assist running via {model_label}..."
                )
                self._active_run["dev_commands"] = []
                skipped_map = self._active_run.setdefault("skipped_stages", {})
                skipped_map.pop("build", None)
                skipped_map.pop("review", None)
                skipped_map.pop("accept", None)
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._recompute_active_provenance_unlocked()
                self._append_activity_unlocked(
                    {
                        "kind": "frontier",
                        "role": "fallback_unblock",
                        "label": f"Frontier assist ({model_label})",
                        "detail": reason or "Frontier model stepping in to finish this build",
                        "status": "warn",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "rescope_cli_started" and self._active_run is not None:
                provider = str(event.get("provider") or "")
                model = str(event.get("model") or "")
                effort = str(event.get("effort") or "")
                model_label = (
                    f"{provider}/{model} ({effort})" if effort else f"{provider}/{model}"
                )
                self._in_flight_tier = "frontier"
                self._in_flight_uncached = 0
                self._active_run["current_stage"] = "rescope"
                self._active_run["current_phase"] = "rescope_cli_running"
                self._active_run["active_tier"] = "frontier"
                self._active_run["active_model"] = model_label
                self._active_run["current_action"] = f"Breaking issue into smaller tasks ({model_label})..."
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "frontier",
                        "role": "rescoper",
                        "label": f"Task breakdown ({model_label})",
                        "detail": "Breaking oversized issue into smaller tasks",
                        "status": "running",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "block_resolver_started" and self._active_run is not None:
                provider = str(event.get("provider") or "")
                model = str(event.get("model") or "")
                effort = str(event.get("effort") or "")
                model_label = (
                    f"{provider}/{model} ({effort})" if effort else f"{provider}/{model}"
                )
                self._in_flight_tier = "frontier"
                self._in_flight_uncached = 0
                self._active_run["current_stage"] = "block_resolver"
                self._active_run["current_phase"] = "block_resolver_running"
                self._active_run["active_tier"] = "frontier"
                self._active_run["active_model"] = model_label
                self._active_run["current_action"] = (
                    f"Diagnosing and resolving block via {model_label}..."
                )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "frontier",
                        "role": "block_resolver",
                        "label": f"Frontier Block Resolver ({model_label})",
                        "detail": "Inspecting issue history, worktree, and repository to diagnose block",
                        "status": "running",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "block_resolver_diagnosed" and self._active_run is not None:
                category = str(event.get("category") or "")
                action = str(event.get("action") or "")
                root_cause = str(event.get("root_cause") or "")
                self._active_run["current_action"] = (
                    f"Diagnosed {category} → applying {action}..."
                )
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "frontier",
                        "role": "block_resolver",
                        "label": f"Diagnosis: {category} ({action})",
                        "detail": root_cause[:300],
                        "status": "ok",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "block_resolver_verification" and self._active_run is not None:
                passed = bool(event.get("passed"))
                summary_txt = str(event.get("summary") or "")
                self._active_run["current_action"] = (
                    "Verification checks passed; pushing PR..."
                    if passed
                    else "Verification checks failed; preserving WIP..."
                )
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "tool",
                        "role": "block_resolver",
                        "label": "Deterministic verification " + ("passed" if passed else "failed"),
                        "detail": summary_txt[:300],
                        "status": "ok" if passed else "error",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "block_resolver_completed" and self._active_run is not None:
                resolved = bool(event.get("resolved"))
                action_taken = str(event.get("action_taken") or "")
                final_status = str(event.get("final_status") or "")
                reason_txt = str(event.get("reason") or "")
                self._active_run["current_action"] = (
                    f"Resolved ({action_taken} → {final_status})"
                    if resolved
                    else f"Paused in {final_status}"
                )
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "frontier",
                        "role": "block_resolver",
                        "label": f"Block resolver: {action_taken} → {final_status}",
                        "detail": reason_txt[:300],
                        "status": "ok" if resolved else "warn",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "uat_cli_started" and self._active_run is not None:
                provider = str(event.get("provider") or "")
                model = str(event.get("model") or "")
                effort = str(event.get("effort") or "")
                self._in_flight_tier = "frontier"
                self._in_flight_uncached = 0
                self._active_run["current_stage"] = "merge"
                self._active_run["current_phase"] = "uat_cli_running"
                self._active_run["active_tier"] = "frontier"
                self._active_run["active_model"] = f"{provider}/{model} ({effort})"
                self._active_run["current_action"] = (
                    f"Running final Merge gate review ({model})..."
                )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "frontier",
                        "role": "merge",
                        "label": f"Merge gate review ({model})",
                        "detail": "Checking all acceptance criteria, diff quality, and security before merge",
                        "status": "running",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "parent_acceptance_started" and self._active_run is not None:
                parent_num = event.get("parent_issue")
                parent_title = str(event.get("parent_title") or "")
                provider = str(event.get("provider") or "")
                model = str(event.get("model") or "")
                effort = str(event.get("effort") or "")
                model_label = (
                    f"{provider}/{model} ({effort})" if effort else f"{provider}/{model}"
                )
                self._in_flight_tier = "frontier"
                self._in_flight_uncached = 0
                self._active_run["current_stage"] = "parent_accept"
                self._active_run["current_phase"] = "parent_acceptance_running"
                self._active_run["active_tier"] = "frontier"
                self._active_run["active_model"] = model_label
                self._active_run["parent_accept_issue_number"] = _parse_split_from_value(
                    parent_num
                )
                self._active_run["parent_accept_issue_title"] = parent_title
                parent_ref = f"#{parent_num}" if parent_num is not None else "parent story"
                self._active_run["current_action"] = (
                    f"Verifying parent user story {parent_ref} end-to-end before closing..."
                )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "frontier",
                        "role": "parent_accept",
                        "label": f"Parent story check ({parent_ref})",
                        "detail": parent_title or "Verifying all parent acceptance criteria across merged tasks",
                        "status": "running",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "parent_acceptance_completed" and self._active_run is not None:
                parent_num = event.get("parent_issue")
                decision_raw = str(event.get("decision") or "")
                summary_txt = str(event.get("summary") or "")
                gaps_count = int(event.get("gaps_count") or 0)
                parent_ref = f"#{parent_num}" if parent_num is not None else "parent story"
                self._active_run["last_activity_at"] = ts
                if decision_raw == "approve":
                    label_txt = f"Parent story {parent_ref} verified"
                    status_val = "ok"
                elif decision_raw == "needs_followup":
                    label_txt = f"Parent story {parent_ref} needs follow-up ({gaps_count} gap(s))"
                    status_val = "warn"
                else:
                    label_txt = f"Parent story {parent_ref} check failed"
                    status_val = "error"
                self._append_activity_unlocked(
                    {
                        "kind": "frontier",
                        "role": "parent_accept",
                        "label": label_txt,
                        "detail": summary_txt[:220],
                        "status": status_val,
                        "timestamp": ts,
                    }
                )

            elif ev_type == "self_heal_assessed" and self._active_run is not None:
                heal_action = str(event.get("heal_action") or "")
                suspected_bug = bool(event.get("suspected_factory_bug", False))
                diagnosis = str(event.get("diagnosis") or "")
                action_txt = str(event.get("action") or "")
                self._active_run["last_activity_at"] = ts
                if heal_action != "escalate_needs_human":
                    self._active_run["current_action"] = action_txt or "Self-healing run..."
                    label_txt = "Self-heal triggered"
                    status_val = "warn"
                elif suspected_bug:
                    label_txt = "Suspected factory bug detected"
                    status_val = "error"
                else:
                    label_txt = "Needs human decision"
                    status_val = "error"
                self._append_activity_unlocked(
                    {
                        "kind": "repair",
                        "role": "self_heal",
                        "label": label_txt,
                        "detail": f"{diagnosis} {action_txt}".strip()[:240],
                        "status": status_val,
                        "timestamp": ts,
                    }
                )

            elif ev_type == "stage_completed" and self._active_run is not None:
                self._in_flight_uncached = 0
                self._active_run["last_activity_at"] = ts
                self._active_run["action_started_at"] = ts
                self._active_run["stages"].append(
                    {
                        "role": event.get("role", ""),
                        "stage": event.get("stage", ""),
                        "model": event.get("model", ""),
                        "iteration": event.get("iteration", 0),
                        "decision": event.get("decision", ""),
                        "rework_cycles": event.get("rework_cycles", 0),
                        "usage": event.get("usage", {}),
                        "summary": event.get("summary", ""),
                        "timestamp": ts,
                    }
                )
                if isinstance(event.get("total_usage"), dict):
                    self._active_run["usage"] = event["total_usage"]
                if event.get("pr_number") is not None:
                    self._active_run["pr_number"] = event["pr_number"]
                if event.get("pr_url"):
                    self._active_run["pr_url"] = str(event["pr_url"])
                raw_planned = event.get("files_to_modify")
                if isinstance(raw_planned, list) and raw_planned:
                    existing_planned = list(self._active_run.get("planned_files") or [])
                    for fpath in raw_planned:
                        if isinstance(fpath, str) and fpath.strip() and fpath not in existing_planned:
                            existing_planned.append(fpath)
                    self._active_run["planned_files"] = existing_planned
                self._recompute_active_provenance_unlocked()
                decision_raw = str(event.get("decision") or "")
                decision_labels = {
                    "proceed": "Done",
                    "approve": "Approved",
                    "pass": "Passed",
                    "reject": "Rejected",
                    "fail": "Failed",
                    "request_changes": "Changes requested",
                    "needs_rescope": "Needs breakdown",
                    "blocked": "Blocked",
                    "error": "Error",
                    "published": "PR updated",
                    "merged": "Merged",
                }
                decision_label = decision_labels.get(decision_raw.lower(), decision_raw.replace("_", " ").capitalize())
                self._append_activity_unlocked(
                    {
                        "kind": "stage",
                        "role": str(event.get("role") or ""),
                        "label": f"Finished: {decision_label}" if decision_label else "Stage complete",
                        "detail": str(event.get("summary") or ""),
                        "status": (
                            "error"
                            if decision_raw
                            in {"fail", "reject", "blocked", "request_changes", "error"}
                            else "ok"
                        ),
                        "timestamp": ts,
                    }
                )

            elif ev_type == "rework_triggered" and self._active_run is not None:
                self._active_run["last_activity_at"] = ts
                self._active_run["rework_cycles"] = event.get(
                    "rework_cycles", self._active_run["rework_cycles"]
                )
                if "dev_retry_cycles" in event:
                    self._active_run["dev_retry_cycles"] = event["dev_retry_cycles"]
                if "stagnant_cycles" in event:
                    self._active_run["stagnant_cycles"] = event["stagnant_cycles"]
                self._active_run["rework_events"].append(
                    {
                        "rework_cycles": event.get("rework_cycles", 0),
                        "dev_retry_cycles": event.get("dev_retry_cycles", 0),
                        "is_dev_retry": bool(event.get("is_dev_retry", False)),
                        "stagnant_cycles": event.get("stagnant_cycles", 0),
                        "made_progress": event.get("made_progress", True),
                        "rejecting_gate": event.get("rejecting_gate", ""),
                        "summary": event.get("summary", ""),
                        "feedback": event.get("feedback", ""),
                        "timestamp": ts,
                    }
                )

            elif ev_type == "router_decision" and self._active_run is not None:
                phase = str(event.get("phase") or "").strip().lower()
                decision_obj = event.get("decision")
                if isinstance(decision_obj, dict) and phase in {"plan", "pre_build", "pre_merge"}:
                    rd = self._active_run.get("router_decisions")
                    if not isinstance(rd, dict):
                        rd = {"plan": None, "pre_build": None, "pre_merge": None}
                    rd[phase] = dict(decision_obj)
                    self._active_run["router_decisions"] = rd
                    self._active_run["last_activity_at"] = ts
                    route_val = str(decision_obj.get("route") or "")
                    risk_val = str(decision_obj.get("risk_level") or "low")
                    consolidated = bool(decision_obj.get("consolidated_adversarial_security", False))
                    reasons_list = [str(r) for r in (decision_obj.get("reasons") or []) if r]
                    phase_label = (
                        "Plan routing"
                        if phase == "plan"
                        else ("Build routing" if phase == "pre_build" else "Merge routing")
                    )
                    route_labels = {
                        "frontier_plan": "Frontier Plan",
                        "local_plan": "Local Plan",
                        "local_build": "Local Build",
                        "multi_step_local_build": "Multi-Step Local Build",
                        "frontier_build_escape": "Frontier Assist",
                        "auto_split": "Auto-Split into Tasks",
                        "needs_human": "Needs Human Review",
                        "local_auto_merge": "Local Auto-Merge",
                        "frontier_merge": (
                            "Frontier Merge + Security Audit"
                            if consolidated
                            else "Frontier Merge"
                        ),
                    }
                    route_label = route_labels.get(route_val, route_val.replace("_", " "))
                    self._append_activity_unlocked(
                        {
                            "kind": "routing",
                            "role": "router",
                            "label": f"{phase_label}: {route_label}",
                            "detail": "; ".join(reasons_list[:2]) or f"{risk_val.capitalize()} risk",
                            "status": (
                                "warn"
                                if risk_val == "high" or route_val in {"auto_split", "frontier_build_escape", "needs_human"}
                                else "ok"
                            ),
                            "timestamp": ts,
                        }
                    )

            elif ev_type == "stage_skipped" and self._active_run is not None:
                raw_stages = event.get("stages")
                if isinstance(raw_stages, list):
                    stage_list = [str(s) for s in raw_stages if s]
                elif event.get("stage"):
                    stage_list = [str(event["stage"])]
                else:
                    stage_list = []
                reason = str(event.get("reason") or "").strip() or "Skipped"
                skipped_map = self._active_run.setdefault("skipped_stages", {})
                newly_skipped: list[str] = []
                for raw_s in stage_list:
                    norm_s = _normalize_pipeline_stage_key(raw_s)
                    if not norm_s:
                        continue
                    if norm_s not in skipped_map:
                        newly_skipped.append(norm_s)
                    skipped_map[norm_s] = reason
                self._active_run["last_activity_at"] = ts
                if newly_skipped:
                    pretty_names = ", ".join(s.capitalize() for s in newly_skipped)
                    self._append_activity_unlocked(
                        {
                            "kind": "routing",
                            "role": newly_skipped[0] if len(newly_skipped) == 1 else "router",
                            "label": f"Skipped {pretty_names}",
                            "detail": reason,
                            "status": "ok",
                            "timestamp": ts,
                        }
                    )

            elif ev_type == "run_paused" and self._active_run is not None:
                paused_stage = str(
                    event.get("stage") or self._active_run.get("current_stage") or ""
                )
                paused_detail = str(
                    event.get("detail") or "Paused — waiting for resume..."
                )
                paused_reason = str(event.get("reason") or "")
                individually_paused = bool(
                    event.get("individually_paused", False)
                    or self._active_run.get("pause_requested", False)
                )
                self._active_run["paused"] = True
                self._active_run["pause_requested"] = individually_paused
                self._active_run["paused_at"] = ts
                self._active_run["paused_reason"] = paused_reason
                self._active_run["paused_stage"] = paused_stage
                self._active_run["paused_detail"] = paused_detail
                self._active_run["current_phase"] = "paused"
                self._active_run["current_action"] = paused_detail
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                tp = self._active_run["throughput"]
                tp["streaming_state"] = "idle"
                tp["current_tps"] = 0.0
                self._append_activity_unlocked(
                    {
                        "kind": "pause",
                        "role": paused_stage or "factory",
                        "label": "Paused",
                        "detail": paused_detail,
                        "status": "warn",
                        "timestamp": ts,
                    }
                )
                paused_rid = str(event.get("run_id") or self._active_run.get("run_id") or "")
                if paused_rid:
                    snap_copy = self._snapshot_active_run_unlocked(self._active_run)
                    self._pause_store.update_active_run_snapshot(paused_rid, snap_copy)

            elif ev_type == "run_resumed" and self._active_run is not None:
                resumed_stage = str(
                    event.get("stage") or self._active_run.get("current_stage") or ""
                )
                paused_secs = max(0.0, float(event.get("paused_seconds") or 0.0))
                prev_total = float(self._active_run.get("total_paused_seconds") or 0.0)
                self._active_run["paused"] = False
                self._active_run["pause_requested"] = False
                self._active_run["paused_at"] = None
                self._active_run["paused_reason"] = ""
                self._active_run["paused_stage"] = ""
                self._active_run["paused_detail"] = ""
                self._active_run["total_paused_seconds"] = round(prev_total + paused_secs, 2)
                self._active_run["current_phase"] = "running"
                self._active_run["current_action"] = (
                    f"Resumed ({resumed_stage.replace('_', ' ')})..."
                    if resumed_stage
                    else "Resumed..."
                )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "pause",
                        "role": resumed_stage or "factory",
                        "label": "Resumed",
                        "detail": f"Resumed after {paused_secs:.1f}s paused",
                        "status": "ok",
                        "timestamp": ts,
                    }
                )
                resumed_rid = str(event.get("run_id") or self._active_run.get("run_id") or "")
                if resumed_rid:
                    self._pause_store.remove_paused_run(resumed_rid)

            elif ev_type == "run_finished":
                if isinstance(event.get("summary"), dict):
                    last_dict = dict(event["summary"])
                    rid = str(last_dict.get("run_id") or "")
                    inferred_skipped: dict[str, str] = {}
                    if rid:
                        role_events = self.audit.get_role_events(rid)
                        last_dict["provenance"] = compute_run_provenance(role_events)
                        inferred_skipped = _infer_last_run_skipped_stages(last_dict, role_events)
                        if not last_dict.get("router_decisions"):
                            last_dict["router_decisions"] = self.audit.get_router_decisions(rid)
                    elif self._active_run:
                        if isinstance(self._active_run.get("provenance"), dict):
                            last_dict["provenance"] = dict(self._active_run["provenance"])
                        if isinstance(self._active_run.get("router_decisions"), dict):
                            last_dict["router_decisions"] = dict(self._active_run["router_decisions"])
                    active_skipped = (
                        dict(self._active_run.get("skipped_stages") or {})
                        if self._active_run is not None
                        else {}
                    )
                    merged_skipped = {**inferred_skipped, **active_skipped}
                    if merged_skipped:
                        last_dict["skipped_stages"] = merged_skipped
                    self._last_run = last_dict
                    enriched_summary = last_dict
                self._active_run = None
                self._in_flight_tier = "local"
                self._in_flight_uncached = 0
                self._committed_gen_seconds = 0.0
                self._committed_comp_tokens = 0
                self._invalidate_board_cache_unlocked()

            if self._active_run is not None:
                effective_run_id = str(self._active_run.get("run_id") or target_run_id or "")
                if effective_run_id:
                    self._active_runs[effective_run_id] = self._active_run
                    self._run_metrics[effective_run_id] = {
                        "in_flight_tier": self._in_flight_tier,
                        "in_flight_uncached": self._in_flight_uncached,
                        "committed_gen_seconds": self._committed_gen_seconds,
                        "committed_comp_tokens": self._committed_comp_tokens,
                    }
                    # Bind run_id onto matching worker slot for per-run cancellation and tracking.
                    issue_num_val = self._active_run.get("issue_number")
                    for slot in self._active_worker_slots.values():
                        if slot.get("run_id") == effective_run_id or (
                            slot.get("run_id") is None
                            and isinstance(issue_num_val, int)
                            and slot.get("issue_number") == issue_num_val
                        ):
                            slot["run_id"] = effective_run_id
                            break
                active_snapshot = self._snapshot_active_run_unlocked(self._active_run)
            else:
                effective_run_id = target_run_id
                if target_run_id:
                    self._active_runs.pop(target_run_id, None)
                    self._run_metrics.pop(target_run_id, None)

            # Maintain legacy pointer to the primary active run.
            self._active_run = next(iter(self._active_runs.values()), None)
            active_run_ids = list(self._active_runs.keys())
            active_runs_count = len(active_run_ids)

        if active_snapshot is not None:
            outbound = {
                **event,
                "run_id": effective_run_id or active_snapshot.get("run_id"),
                "active_run": active_snapshot,
                "active_runs_count": active_runs_count,
                "active_run_ids": active_run_ids,
            }
        elif ev_type == "run_finished" and enriched_summary is not None:
            outbound = {
                **event,
                "run_id": effective_run_id or enriched_summary.get("run_id"),
                "summary": enriched_summary,
                "active_runs_count": active_runs_count,
                "active_run_ids": active_run_ids,
            }
        else:
            outbound = {
                **event,
                "active_runs_count": active_runs_count,
                "active_run_ids": active_run_ids,
            }
        self.broadcast(outbound)
        if ev_type == "run_finished" and isinstance(event.get("summary"), dict):
            try:
                summary_obj = RunSummary.model_validate(event["summary"])
                if not summary_obj.target_repo:
                    summary_obj = summary_obj.model_copy(
                        update={"target_repo": self.config.target_repo}
                    )
                self.notifications.notify_from_summary(summary_obj)
            except Exception:  # noqa: BLE001
                logger.debug("Failed to process run_finished notification", exc_info=True)
        if ev_type in {"run_started", "run_finished"}:
            self._broadcast_board_updated()
            if self._pause_controller.is_paused:
                self._broadcast_pause_state()

    # ------------------------------------------------------------------
    # Human-Needed Notifications
    # ------------------------------------------------------------------

    def _on_notification_created(self, notification: dict[str, Any]) -> None:
        unread = self.audit.count_unread_notifications()
        self.broadcast(
            {
                "type": "notification",
                "notification": notification,
                "unread_count": unread,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )

    def list_notifications(
        self,
        *,
        limit: int = 50,
        unread_only: bool = False,
        since_id: int | None = None,
        scope: str = "all",
    ) -> dict[str, Any]:
        repo_filter = self.config.target_repo if scope == "repo" else None
        items = self.audit.list_notifications(
            limit=limit,
            unread_only=unread_only,
            since_id=since_id,
            target_repo=repo_filter,
        )
        unread_count = self.audit.count_unread_notifications(target_repo=repo_filter)
        latest_id = self.audit.latest_notification_id(target_repo=repo_filter)
        return {
            "notifications": items,
            "unread_count": unread_count,
            "latest_id": latest_id,
            "scope": scope,
            "target_repo": self.config.target_repo,
        }

    def acknowledge_notification(self, notification_id: int) -> dict[str, Any]:
        updated = self.audit.acknowledge_notification(notification_id)
        if updated is None:
            raise KeyError(f"Notification {notification_id} not found")
        unread_count = self.audit.count_unread_notifications()
        self.broadcast(
            {
                "type": "notifications_updated",
                "unread_count": unread_count,
                "acknowledged_id": notification_id,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return {
            "notification": updated,
            "unread_count": unread_count,
        }

    def acknowledge_all_notifications(self, *, scope: str = "all") -> dict[str, Any]:
        repo_filter = self.config.target_repo if scope == "repo" else None
        cleared = self.audit.acknowledge_all_notifications(target_repo=repo_filter)
        unread_count = self.audit.count_unread_notifications()
        self.broadcast(
            {
                "type": "notifications_updated",
                "unread_count": unread_count,
                "acknowledged_all": True,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return {
            "acknowledged_count": cleared,
            "unread_count": unread_count,
        }

    def get_notification_settings(self) -> dict[str, Any]:
        with self._lock:
            return sanitize_notifications_config(self.config.notifications)

    def update_notification_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.config.notifications = merge_notifications_update(
                self.config.notifications,
                payload,
            )
            self._save_ui_settings_unlocked()
            sanitized = sanitize_notifications_config(self.config.notifications)
        self.broadcast(
            {
                "type": "notification_settings_updated",
                "notifications": sanitized,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return sanitized

    def send_test_notification(self, *, issue_number: int | None = None) -> dict[str, Any]:
        issue_title = ""
        if issue_number is not None:
            try:
                issue = self.github.get_issue(issue_number)
                issue_title = issue.title
            except Exception:  # noqa: BLE001
                issue_title = f"Issue #{issue_number}"
        record = self.notifications.send_test_notification(
            target_repo=self.config.target_repo,
            issue_number=issue_number,
            issue_title=issue_title,
        )
        return {
            "notification": record,
            "delivery_results": list(record.get("delivery_results") or []),
            "unread_count": self.audit.count_unread_notifications(),
        }

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def _invalidate_board_cache_unlocked(self, *, clear_stale: bool = False) -> None:
        self._board_cache = None
        self._board_cache_at = 0.0
        self._board_version += 1
        if clear_stale:
            self._board_stale_cache = None
            self._board_repo_generation += 1

    def invalidate_board_cache(self, *, clear_stale: bool = False) -> None:
        with self._lock:
            self._invalidate_board_cache_unlocked(clear_stale=clear_stale)

    def _broadcast_board_updated(
        self,
        *,
        immediate: bool = False,
        **extra: Any,
    ) -> None:
        """Broadcast `board_updated` with leading+trailing debounce to coalesce rapid mutations."""
        payload: dict[str, Any] = {
            "type": "board_updated",
            "timestamp": datetime.now(UTC).isoformat(),
            **extra,
        }
        debounce = self._board_updated_debounce_seconds
        now = time.monotonic()

        with self._lock:
            if self._closed:
                return
            if immediate or debounce <= 0.0:
                if self._board_updated_timer is not None:
                    self._board_updated_timer.cancel()
                    self._board_updated_timer = None
                self._board_updated_pending_payload = None
                self._board_updated_last_broadcast = now
                send_now = True
            else:
                elapsed = now - self._board_updated_last_broadcast
                if self._board_updated_last_broadcast == 0.0 or elapsed >= debounce:
                    if self._board_updated_timer is not None:
                        self._board_updated_timer.cancel()
                        self._board_updated_timer = None
                    self._board_updated_pending_payload = None
                    self._board_updated_last_broadcast = now
                    send_now = True
                else:
                    self._board_updated_pending_payload = payload
                    send_now = False
                    if self._board_updated_timer is None:
                        delay = max(0.05, debounce - elapsed)
                        timer = threading.Timer(delay, self._flush_debounced_board_updated)
                        timer.daemon = True
                        self._board_updated_timer = timer
                        timer.start()

        if send_now:
            self.broadcast(payload)

    def _flush_debounced_board_updated(self) -> None:
        with self._lock:
            self._board_updated_timer = None
            if self._closed:
                self._board_updated_pending_payload = None
                return
            payload = self._board_updated_pending_payload
            self._board_updated_pending_payload = None
            if payload is None:
                return
            self._board_updated_last_broadcast = time.monotonic()
        self.broadcast(payload)

    def _compute_factory_health_unlocked(self) -> dict[str, Any]:
        from vibefab.factory_health import analyze_factory_health

        try:
            repo_key = (self.config.target_repo or "").strip().lower()
            recent_runs = self.audit.list_runs(limit=20, target_repo=self.config.target_repo)
            return analyze_factory_health(
                recent_runs,
                window=20,
                dismissed_before=self._health_dismissals.get(repo_key),
            ).model_dump()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Factory health analysis failed: %s", exc)
            return {
                "status": "healthy",
                "summary": "Health check unavailable.",
                "analyzed_runs": 0,
                "alerts": [],
            }

    def dismiss_factory_health_alerts(self, alert_id: str | None = None) -> dict[str, Any]:
        """Dismiss one Factory Health alert (or `"all"`) up to the current timestamp."""
        key = (alert_id or "all").strip() or "all"
        now_iso = datetime.now(UTC).isoformat()
        with self._lock:
            repo_key = (self.config.target_repo or "").strip().lower()
            recent_runs = self.audit.list_runs(limit=20, target_repo=self.config.target_repo)
            latest_run_ts = max(
                ((r.finished_at or "").strip() for r in recent_runs if (r.finished_at or "").strip()),
                default="",
            )
            cutoff = max(now_iso, latest_run_ts)
            per_repo = self._health_dismissals.setdefault(repo_key, {})
            per_repo[key] = cutoff
            self._save_ui_settings_unlocked()
            health = self._compute_factory_health_unlocked()
        self.broadcast(
            {
                "type": "factory_health_updated",
                "target_repo": self.config.target_repo,
                "factory_health": health,
                "timestamp": now_iso,
            }
        )
        return {"dismissed": key, "cutoff": cutoff, "factory_health": health}

    def get_overview(self) -> dict[str, Any]:
        from vibefab.uat.executor import default_uat_registry

        with self._lock:
            non_local_roles = {
                RoleName.EXTERNAL_UAT,
                RoleName.FALLBACK_UNBLOCK,
                RoleName.ADVERSARIAL_SECURITY,
                RoleName.RESCOPER,
                RoleName.BLOCK_RESOLVER,
                RoleName.SUMMARIZER,
            }
            active_profile = self.config.get_active_profile()
            roles_summary = {
                role.value: {
                    "model": active_profile.resolve_role(role).model,
                    "max_tool_steps": active_profile.resolve_role(role).max_tool_steps,
                    "max_tokens": active_profile.resolve_role(role).max_tokens,
                }
                for role in RoleName
                if role not in non_local_roles
            }
            profiles_summary: dict[str, dict[str, Any]] = {}
            for profile_name in sorted(self.config.profiles.keys()):
                prof = self.config.profiles[profile_name]
                unique_models: list[str] = []
                for role in RoleName:
                    if role in non_local_roles:
                        continue
                    model_name = prof.resolve_role(role).model
                    if model_name and model_name not in unique_models:
                        unique_models.append(model_name)
                profiles_summary[profile_name] = {
                    "default_model": prof.default.model,
                    "build_model": prof.resolve_role(RoleName.BUILD).model,
                    "models": unique_models,
                    "api_base": prof.default.api_base,
                }
            ext_uat = self.config.external_uat
            fb = self.config.fallback
            adv_sec = self.config.adversarial_security
            sb = self.config.sandbox
            return {
                "target_repo": self.config.target_repo,
                "default_branch": self.config.default_branch,
                "repos_dir": str(self._repos_dir) if self._repos_dir is not None else None,
                "demo_mode": self.demo_mode,
                "active_profile": self.config.active_profile,
                "available_profiles": sorted(self.config.profiles.keys()),
                "profiles": profiles_summary,
                "poll_interval_seconds": self.config.poll_interval_seconds,
                "guardrails": self.config.guardrails.model_dump(),
                "sandbox": {
                    "backend": sb.backend,
                    "allowed_backends": list(sb.allowed_backends),
                    "allow_custom_dockerfile": sb.allow_custom_dockerfile,
                    "image": sb.image,
                    "dockerfile": sb.dockerfile,
                    "network": sb.network,
                    "xvfb": sb.xvfb,
                    "cpus": sb.cpus,
                    "memory": sb.memory,
                    "pids_limit": sb.pids_limit,
                    "ui_verification_enabled": sb.ui_verification.enabled,
                    "ui_verification_mode": sb.ui_verification.mode,
                },
                "fallback": {
                    "enabled": fb.enabled,
                    "provider": fb.provider,
                    "model": fb.model,
                    "effort": fb.effort,
                    "trigger_after_build_retries": fb.trigger_after_build_retries,
                    "max_attempts_per_issue": fb.max_attempts_per_issue,
                },
                "adversarial_security": {
                    "enabled": adv_sec.enabled,
                    "provider": adv_sec.provider,
                    "model": adv_sec.model,
                    "effort": adv_sec.effort,
                    "trigger_on_protected_paths": adv_sec.trigger_on_protected_paths,
                    "trigger_on_risk_surfaces": list(adv_sec.trigger_on_risk_surfaces),
                    "on_provider_error": adv_sec.on_provider_error,
                },
                "router": {
                    "enabled": self.config.router.enabled,
                    "local_max_files": self.config.router.local_max_files,
                    "local_max_subsystems": self.config.router.local_max_subsystems,
                    "local_max_estimated_loc": self.config.router.local_max_estimated_loc,
                    "auto_split_oversized": self.config.router.auto_split_oversized,
                    "max_split_depth": self.config.router.max_split_depth,
                    "allow_frontier_build_escape": self.config.router.allow_frontier_build_escape,
                    "max_frontier_builds_per_day": self.config.router.max_frontier_builds_per_day,
                    "local_auto_merge_enabled": self.config.router.local_auto_merge_enabled,
                    "local_auto_merge_max_loc": self.config.router.local_auto_merge_max_loc,
                    "local_auto_merge_max_files": self.config.router.local_auto_merge_max_files,
                    "local_auto_merge_max_rework_cycles": self.config.router.local_auto_merge_max_rework_cycles,
                    "consolidate_adversarial_and_merge": self.config.router.consolidate_adversarial_and_merge,
                    "skip_frontier_test_rerun_when_verified": self.config.router.skip_frontier_test_rerun_when_verified,
                    "escalate_tier_on_retry": self.config.router.escalate_tier_on_retry,
                    "merge_max_tier": self.config.router.merge_max_tier,
                    "child_pr_max_merge_tier": self.config.router.child_pr_max_merge_tier,
                },
                "external_uat": {
                    "enabled": ext_uat.enabled,
                    "provider": ext_uat.provider,
                    "model": ext_uat.model,
                    "effort": ext_uat.effort,
                    "skill": ext_uat.skill,
                    "run_inline": ext_uat.run_inline,
                    "run_in_daemon": ext_uat.run_in_daemon,
                    "auto_merge": ext_uat.auto_merge,
                    "merge_method": ext_uat.merge_method,
                    "available_providers": default_uat_registry.list_providers(),
                },
                "block_resolver": {
                    "enabled": self.config.block_resolver.enabled,
                    "provider": self.config.block_resolver.provider,
                    "model": self.config.block_resolver.model,
                    "effort": self.config.block_resolver.effort,
                    "run_in_daemon": self.config.block_resolver.run_in_daemon,
                    "max_attempts_per_issue": self.config.block_resolver.max_attempts_per_issue,
                    "max_daily_resolutions": self.config.block_resolver.max_daily_resolutions,
                },
                "skills": {
                    "gate_mode": self.config.skills.gate_mode,
                    "onboard_provider": self._resolved_onboarding_defaults()[0],
                    "onboard_model": self._resolved_onboarding_defaults()[1],
                    "onboard_effort": self._resolved_onboarding_defaults()[2],
                    "auto_onboard_open_pr": self.config.skills.auto_onboard_open_pr,
                },
                "system_audit": {
                    "enabled": self.config.system_audit.enabled,
                    "provider": "mock" if self.demo_mode else self.config.system_audit.provider,
                    "model": "mock-frontier" if self.demo_mode else self.config.system_audit.model,
                    "effort": self.config.system_audit.effort,
                    "auto_trigger_every_n_merges": self.config.system_audit.auto_trigger_every_n_merges,
                    "auto_trigger_on_epic_complete": self.config.system_audit.auto_trigger_on_epic_complete,
                    "notify_on_critical_or_high": self.config.system_audit.notify_on_critical_or_high,
                    "running_audit_id": self.system_audit_engine.get_running_audit_id(
                        self.config.target_repo
                    ),
                },
                "summarizer": self.summarizer.get_status(),
                "roles": roles_summary,
                "factory_health": self._compute_factory_health_unlocked(),
                "provenance_summary": self.audit.get_aggregate_provenance(
                    limit=60, target_repo=self.config.target_repo
                ),
                "github_auth": self.get_github_auth_status(verify=False),
                "notifications": sanitize_notifications_config(self.config.notifications),
                "runtime": self.get_runtime_state(),
            }

    def get_dashboard(
        self,
        *,
        scope: str = "repo",
        days: int = 30,
        benchmark: str | None = None,
        frontier_efficiency: float = 0.65,
    ) -> dict[str, Any]:
        from vibefab.dashboard import compute_dashboard

        normalized_scope: Literal["repo", "all"] = "all" if scope == "all" else "repo"
        with self._lock:
            target_repo = self.config.target_repo
            cached_board = self._board_cache or self._board_stale_cache

        board_issues: list[dict[str, Any]] | None = None
        if isinstance(cached_board, dict) and isinstance(cached_board.get("issues"), list):
            board_issues = cached_board["issues"]
        else:
            try:
                live_board = self.get_board(force_refresh=False)
                if isinstance(live_board, dict) and isinstance(live_board.get("issues"), list):
                    board_issues = live_board["issues"]
            except Exception:  # noqa: BLE001
                board_issues = None

        return compute_dashboard(
            self.audit,
            scope=normalized_scope,
            target_repo=target_repo,
            days=days,
            benchmark_id=benchmark,
            frontier_efficiency=frontier_efficiency,
            board_issues=board_issues,
        ).model_dump()

    def _collect_active_run_ids_unlocked(self) -> list[str]:
        ids: list[str] = list(self._active_runs.keys())
        seen = set(ids)
        for slot in self._active_worker_slots.values():
            rid = str(slot.get("run_id") or slot.get("slot_id") or "")
            if rid and rid not in seen:
                ids.append(rid)
                seen.add(rid)
        return ids

    def get_pause_state(self) -> dict[str, Any]:
        """Return the current factory-wide pause state across all active runs and dispatchers."""
        with self._lock:
            active_ids = self._collect_active_run_ids_unlocked()
        return self._pause_controller.snapshot(active_run_ids=active_ids)

    def _broadcast_pause_state(self) -> None:
        if self._closed:
            return
        self.broadcast(
            {
                "type": "factory_pause_state",
                "pause": self.get_pause_state(),
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )

    def _on_pause_state_changed(self) -> None:
        self._broadcast_pause_state()

    def pause_factory(self, reason: str = "") -> dict[str, Any]:
        """Pause all active work at the next safe turn/step and stop adding or dispatching new work."""
        cleaned = (reason or "").strip()
        already_paused = self._pause_controller.is_paused
        self._pause_controller.pause(reason=cleaned)
        daemon_snapshot: dict[str, Any] | None = None
        with self._lock:
            self._daemon_state["paused"] = True
            daemon_running = bool(self._daemon_state.get("running"))
            daemon_interval = self._daemon_state.get("interval_seconds")
            daemon_profile = self._daemon_state.get("profile")
            if daemon_running:
                self._daemon_state["next_poll_at"] = None
                daemon_snapshot = dict(self._daemon_state)
        state = self.get_pause_state()
        self._pause_store.set_paused(
            True,
            paused_at=state.get("paused_at"),
            reason=str(state.get("reason") or ""),
            auto_resume_on_start=False,
            daemon_was_running=(
                True
                if daemon_running
                else (False if not already_paused else None)
            ),
            daemon_interval_seconds=(
                int(daemon_interval) if daemon_running and daemon_interval is not None else None
            ),
            daemon_profile=(str(daemon_profile) if daemon_running and daemon_profile else None),
        )
        if not already_paused:
            active_count = int(state.get("active_count") or 0)
            detail = (
                f" ({active_count} active run(s) will pause after their current turn/step)"
                if active_count > 0
                else ""
            )
            reason_note = f" Reason: {cleaned}" if cleaned else ""
            self.push_log(
                level="warning",
                logger_name="vibefab.ui",
                message=(
                    f"Factory paused — new work dispatch paused{detail}.{reason_note}"
                ),
            )
        if daemon_snapshot is not None:
            self.broadcast(
                {
                    "type": "daemon_state",
                    "daemon": daemon_snapshot,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        self._broadcast_pause_state()
        self._broadcast_worker_state()
        return state

    def _relaunch_suspended_run(self, meta: dict[str, Any]) -> None:
        """Relaunch a single durably suspended run loaded from disk after a server restart."""
        rid = str(meta.get("run_id") or "").strip()
        kind = str(meta.get("kind") or "issue").strip().lower()
        issue_num = meta.get("issue_number")
        if not isinstance(issue_num, int):
            if rid:
                self._pause_store.remove_paused_run(rid)
            return
        turn_cp = self._pause_store.load_turn_checkpoint(rid) if rid else None
        enriched_meta = dict(meta)
        if turn_cp is not None:
            enriched_meta["turn_checkpoint"] = turn_cp
        run_kwargs = dict(meta.get("run_kwargs") or {}) if isinstance(meta.get("run_kwargs"), dict) else {}
        try:
            if kind == "uat":
                self.start_run_uat(
                    issue_num,
                    provider=run_kwargs.get("provider"),
                    model=run_kwargs.get("model"),
                    effort=run_kwargs.get("effort"),
                    skill=run_kwargs.get("skill"),
                    auto_merge=run_kwargs.get("auto_merge"),
                    run_id_override=rid or None,
                    resume_metadata=enriched_meta,
                )
            elif kind == "rescope":
                self.start_run_rescope(
                    issue_num,
                    provider=run_kwargs.get("provider"),
                    model=run_kwargs.get("model"),
                    effort=run_kwargs.get("effort"),
                    skill=run_kwargs.get("skill"),
                    auto_apply=run_kwargs.get("auto_apply"),
                    run_id_override=rid or None,
                    resume_metadata=enriched_meta,
                )
            elif kind == "block_resolver":
                self.start_run_resolve_block(
                    issue_num,
                    provider=run_kwargs.get("provider"),
                    model=run_kwargs.get("model"),
                    effort=run_kwargs.get("effort"),
                    force=True,
                    run_id_override=rid or None,
                    resume_metadata=enriched_meta,
                )
            else:
                self._launch_single_run(
                    issue_number=issue_num,
                    force_rework=bool(meta.get("is_rework", False)),
                    profile=(str(meta["profile"]) if meta.get("profile") else None),
                    allow_unready=True,
                    run_id_override=rid or None,
                    resume_metadata=enriched_meta,
                )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to relaunch durably paused run %s (issue #%d): %s", rid, issue_num, exc)
            if rid:
                self._pause_store.remove_paused_run(rid)
            self.push_log(
                level="error",
                logger_name="vibefab.ui",
                message=f"Could not resume persisted paused run {rid} (issue #{issue_num}): {exc}",
                run_id=rid or None,
                issue_number=issue_num,
            )

    def _occupied_parallel_slots_unlocked(self) -> int:
        """Count parallel slots occupied by live workers plus durably suspended paused runs.

        Paused runs (whether parked live threads or disk-suspended checkpoints) always keep
        their parallel slot so another issue cannot take their spot.
        """
        slot_run_ids = {
            str(slot.get("run_id") or "")
            for slot in self._active_worker_slots.values()
            if slot.get("run_id")
        }
        suspended_only = sum(1 for rid in self._suspended_runs if rid not in slot_run_ids)
        return len(self._active_worker_slots) + suspended_only

    def pause_run(self, run_id: str, reason: str = "") -> dict[str, Any]:
        """Request cooperative pause of a single active run while preserving its parallel slot."""
        rid = (run_id or "").strip()
        if not rid:
            raise KeyError("Missing run_id")
        cleaned = (reason or "").strip()

        found = False
        issue_num: int | None = None
        is_suspended = False
        active_snapshot: dict[str, Any] | None = None
        with self._lock:
            if rid in self._suspended_runs:
                found = True
                is_suspended = True
                meta = self._suspended_runs[rid]
                meta["individually_paused"] = True
                raw_num = meta.get("issue_number")
                if isinstance(raw_num, int):
                    issue_num = raw_num
            for slot in self._active_worker_slots.values():
                if slot.get("run_id") == rid:
                    found = True
                    raw_num = slot.get("issue_number")
                    if isinstance(raw_num, int):
                        issue_num = raw_num
                    break
            if rid in self._active_runs:
                found = True
                run_obj = self._active_runs[rid]
                if issue_num is None and isinstance(run_obj.get("issue_number"), int):
                    issue_num = int(run_obj["issue_number"])
                run_obj["pause_requested"] = True
                if cleaned and not run_obj.get("paused_reason"):
                    run_obj["paused_reason"] = cleaned
                active_snapshot = self._snapshot_active_run_unlocked(run_obj)

        if not found:
            raise KeyError(f"Active run '{rid}' not found")

        already_paused = self._pause_controller.is_run_individually_paused(rid)
        self._pause_controller.pause_run(rid, reason=cleaned)
        if is_suspended:
            self._pause_store.upsert_paused_run(
                rid,
                {
                    "individually_paused": True,
                    **({"paused_reason": cleaned} if cleaned else {}),
                },
            )
            if active_snapshot is not None:
                self._pause_store.update_active_run_snapshot(rid, active_snapshot)

        if not already_paused:
            issue_label = f" (issue #{issue_num})" if issue_num is not None else ""
            reason_note = f" Reason: {cleaned}" if cleaned else ""
            self.push_log(
                level="warning",
                logger_name="vibefab.ui",
                message=(
                    f"Pause requested for run {rid}{issue_label} — will pause after current "
                    f"turn/step and retain its parallel slot.{reason_note}"
                ),
                run_id=rid,
                issue_number=issue_num,
            )

        if active_snapshot is not None:
            self.broadcast(
                {
                    "type": "active_run_update",
                    "run_id": rid,
                    "active_run": active_snapshot,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        state = self.get_pause_state()
        self._broadcast_pause_state()
        self._broadcast_worker_state()
        return {
            "paused": True,
            "run_id": rid,
            "issue_number": issue_num,
            "pause": state,
        }

    def resume_run(self, run_id: str) -> dict[str, Any]:
        """Resume a single individually paused run at its exact parked step."""
        rid = (run_id or "").strip()
        if not rid:
            raise KeyError("Missing run_id")
        if self._pause_controller.is_paused:
            raise RuntimeError(
                "Factory is paused — resume the factory before resuming individual runs."
            )

        found = False
        issue_num: int | None = None
        suspended_meta: dict[str, Any] | None = None
        active_snapshot: dict[str, Any] | None = None
        with self._lock:
            if rid in self._suspended_runs:
                found = True
                suspended_meta = dict(self._suspended_runs.pop(rid))
                raw_num = suspended_meta.get("issue_number")
                if isinstance(raw_num, int):
                    issue_num = raw_num
                self._active_runs.pop(rid, None)
                self._run_metrics.pop(rid, None)
                self._active_run = next(iter(self._active_runs.values()), None)
                self._worker_running = bool(self._active_worker_slots or self._active_runs)
            else:
                for slot in self._active_worker_slots.values():
                    if slot.get("run_id") == rid:
                        found = True
                        raw_num = slot.get("issue_number")
                        if isinstance(raw_num, int):
                            issue_num = raw_num
                        break
                if rid in self._active_runs:
                    found = True
                    run_obj = self._active_runs[rid]
                    if issue_num is None and isinstance(run_obj.get("issue_number"), int):
                        issue_num = int(run_obj["issue_number"])
                    run_obj["pause_requested"] = False
                    active_snapshot = self._snapshot_active_run_unlocked(run_obj)

        if not found:
            raise KeyError(f"Active run '{rid}' not found")

        self._pause_controller.resume_run(rid)
        if suspended_meta is not None:
            suspended_meta["individually_paused"] = False
            self._relaunch_suspended_run(suspended_meta)
        else:
            self._pause_store.remove_paused_run(rid)
            if active_snapshot is not None:
                self.broadcast(
                    {
                        "type": "active_run_update",
                        "run_id": rid,
                        "active_run": active_snapshot,
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )

        issue_label = f" (issue #{issue_num})" if issue_num is not None else ""
        self.push_log(
            level="info",
            logger_name="vibefab.ui",
            message=f"Resumed run {rid}{issue_label}.",
            run_id=rid,
            issue_number=issue_num,
        )
        state = self.get_pause_state()
        self._broadcast_pause_state()
        self._broadcast_worker_state()
        return {
            "resumed": True,
            "run_id": rid,
            "issue_number": issue_num,
            "pause": state,
        }

    def resume_factory(self) -> dict[str, Any]:
        """Resume factory-wide pause and re-enable new work dispatch.

        Individually paused runs stay cleanly parked and retain their parallel quota slots.
        """
        was_paused = self._pause_controller.is_paused
        daemon_snapshot: dict[str, Any] | None = None
        with self._lock:
            suspended_to_resume: list[dict[str, Any]] = []
            remaining_suspended: dict[str, dict[str, Any]] = {}
            for rid, meta in self._suspended_runs.items():
                if bool(meta.get("individually_paused", False)):
                    remaining_suspended[rid] = meta
                else:
                    suspended_to_resume.append(dict(meta))
            self._suspended_runs = remaining_suspended
            daemon_resume = dict(self._saved_daemon_resume)
            self._saved_daemon_resume.clear()
            for meta in suspended_to_resume:
                rid = str(meta.get("run_id") or "")
                if rid and rid in self._active_runs:
                    self._active_runs.pop(rid, None)
                    self._run_metrics.pop(rid, None)
            self._active_run = next(iter(self._active_runs.values()), None)
            self._worker_running = bool(self._active_worker_slots or self._active_runs)
            self._daemon_state["paused"] = False
            if self._daemon_state.get("running"):
                daemon_snapshot = dict(self._daemon_state)
        self._pause_controller.resume()
        self._pause_store.set_paused(False, clear_runs=False)

        for meta in suspended_to_resume:
            self._relaunch_suspended_run(meta)

        self._daemon_wake.set()

        if daemon_resume.get("was_running") and not self._daemon_state.get("running"):
            try:
                self.start_daemon(
                    interval_seconds=daemon_resume.get("interval_seconds"),
                    profile=daemon_resume.get("profile"),
                )
                daemon_snapshot = None  # start_daemon already broadcasts daemon_state
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not restart daemon after durable resume: %s", exc)

        state = self.get_pause_state()
        if was_paused:
            relaunch_note = (
                f" Relaunched {len(suspended_to_resume)} persisted run(s) from checkpoint."
                if suspended_to_resume
                else ""
            )
            self.push_log(
                level="info",
                logger_name="vibefab.ui",
                message=f"Factory resumed — parked runs and new work dispatch resumed.{relaunch_note}",
            )
        if daemon_snapshot is not None:
            self.broadcast(
                {
                    "type": "daemon_state",
                    "daemon": daemon_snapshot,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        self._broadcast_pause_state()
        self._broadcast_worker_state()
        return state

    def get_runtime_state(self) -> dict[str, Any]:
        with self._lock:
            active_runs_list = [
                self._snapshot_active_run_unlocked(run_obj)
                for run_obj in self._active_runs.values()
            ]
            active_copy: dict[str, Any] | None = active_runs_list[0] if active_runs_list else None
            max_parallel = self.config.parallel.effective_max_parallel
            daemon_running = bool(self._daemon_state.get("running"))
            scheduler_status_payload = (
                self._hw_controller.evaluate(
                    self._active_worker_snapshots_unlocked(),
                    sample_if_empty=False,
                ).model_dump()
                if daemon_running
                else None
            )
            active_ids = self._collect_active_run_ids_unlocked()
            pause_payload = self._pause_controller.snapshot(active_run_ids=active_ids)
            return {
                "worker_state": (
                    "running"
                    if (self._worker_running or bool(self._active_worker_slots) or bool(active_runs_list))
                    else "idle"
                ),
                "pause": pause_payload,
                "active_run": active_copy,
                "active_runs": active_runs_list,
                "max_parallel_issues": max_parallel,
                "scheduler_status": scheduler_status_payload,
                "last_run": dict(self._last_run) if self._last_run is not None else None,
                "last_error": self._last_error,
                "daemon": dict(self._daemon_state),
                "recent_logs": list(self._logs)[-120:],
                "unread_notifications": self.audit.count_unread_notifications(),
            }

    def _execute_board_fetch(self, flight: _BoardFetchFlight) -> None:
        should_broadcast = False
        try:
            with self._lock:
                target_repo = (self.config.target_repo or "").strip()
            if not target_repo or "/" not in target_repo:
                payload = build_board_payload(
                    issues=[],
                    open_prs=[],
                    audit=self.audit,
                    target_repo="",
                )
            else:
                issues = self.github.list_issues(state="all")
                open_prs = self.github.list_open_prs()
                payload = build_board_payload(
                    issues=issues,
                    open_prs=open_prs,
                    audit=self.audit,
                    target_repo=target_repo,
                )
            payload["fetched_at"] = datetime.now(UTC).isoformat()
            fetched_mono = time.monotonic()
            flight.result = payload
            with self._lock:
                if self._board_repo_generation == flight.repo_generation:
                    self._board_stale_cache = payload
                    if self._board_version == flight.version:
                        self._board_cache = payload
                        self._board_cache_at = fetched_mono
                    should_broadcast = flight.broadcast_on_finish and not self._closed
        except BaseException as exc:  # noqa: BLE001
            flight.error = exc
            if flight.broadcast_on_finish:
                logger.warning("Background board cache refresh failed: %s", exc)
        finally:
            with self._lock:
                if self._board_refresh_in_flight is flight:
                    self._board_refresh_in_flight = None
            flight.done.set()

        if should_broadcast:
            self._broadcast_board_updated(source="cache_refresh")

    def get_board(self, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        wait_flight: _BoardFetchFlight | None = None
        run_flight: _BoardFetchFlight | None = None
        bg_flight: _BoardFetchFlight | None = None
        stale_response: dict[str, Any] | None = None

        with self._lock:
            if (
                not force_refresh
                and self._board_cache is not None
                and self._board_cache_ttl > 0
                and (now - self._board_cache_at) < self._board_cache_ttl
            ):
                return self._board_cache

            if (
                not force_refresh
                and self._board_cache_ttl > 0
                and self._board_stale_cache is not None
            ):
                stale_response = {**self._board_stale_cache, "stale": True}
                existing = self._board_refresh_in_flight
                if (
                    existing is None
                    or existing.repo_generation != self._board_repo_generation
                    or existing.version != self._board_version
                ):
                    bg_flight = _BoardFetchFlight(
                        repo_generation=self._board_repo_generation,
                        version=self._board_version,
                        broadcast_on_finish=True,
                    )
                    self._board_refresh_in_flight = bg_flight
            else:
                existing = self._board_refresh_in_flight
                if (
                    existing is not None
                    and existing.repo_generation == self._board_repo_generation
                    and existing.version == self._board_version
                ):
                    wait_flight = existing
                else:
                    run_flight = _BoardFetchFlight(
                        repo_generation=self._board_repo_generation,
                        version=self._board_version,
                        broadcast_on_finish=False,
                    )
                    self._board_refresh_in_flight = run_flight

        if stale_response is not None:
            if bg_flight is not None and not self._closed:
                threading.Thread(
                    target=self._execute_board_fetch,
                    args=(bg_flight,),
                    name="vibefab-board-refresh",
                    daemon=True,
                ).start()
            return stale_response

        if wait_flight is not None:
            wait_flight.done.wait()
            if wait_flight.error is not None:
                raise wait_flight.error
            if wait_flight.result is None:
                raise RuntimeError("Board refresh completed without a payload.")
            return wait_flight.result

        assert run_flight is not None
        self._execute_board_fetch(run_flight)
        if run_flight.error is not None:
            raise run_flight.error
        if run_flight.result is None:
            raise RuntimeError("Board refresh completed without a payload.")
        return run_flight.result

    def get_issue_detail(self, issue_number: int) -> dict[str, Any]:
        issue = self.github.get_issue(issue_number)
        all_issues = self.github.list_issues(state="all")
        open_prs = self.github.list_open_prs()
        # Attach PR comments when fetching issue detail.
        matching_pr = self.github.find_open_pr_for_issue(issue_number)
        if matching_pr is not None:
            open_prs = [matching_pr if p.number == matching_pr.number else p for p in open_prs]
        return build_issue_detail_payload(
            issue=issue,
            all_issues=all_issues,
            open_prs=open_prs,
            audit=self.audit,
            target_repo=self.config.target_repo,
        )

    def mark_issue_ready(self, issue_number: int) -> dict[str, Any]:
        """Transition an open backlog or unlabeled issue to `status:ready`."""
        issue = self.github.get_issue(issue_number)
        if issue.is_pull_request:
            raise ValueError(f"#{issue_number} is a pull request, not an issue.")
        if issue.state != "open":
            raise ValueError(
                f"Issue #{issue_number} is {issue.state} and cannot be marked ready."
            )
        if issue.has_label(StatusLabel.IN_PROGRESS.value):
            raise RuntimeError(
                f"Issue #{issue_number} is currently in progress and cannot be marked ready."
            )
        self.github.set_status_label(issue_number, StatusLabel.READY)
        with self._lock:
            self._invalidate_board_cache_unlocked()
        self._broadcast_board_updated()
        return self.get_issue_detail(issue_number)

    def _collect_refinement_events_for_issue(
        self,
        issue_number: int,
        target_repo: str,
    ) -> list[dict[str, Any]]:
        sessions = self.refinement_store.list_sessions(repo_full_name=target_repo, limit=200)
        sessions.sort(key=lambda s: (s.created_at or "", s.updated_at or ""))
        matched: list[dict[str, Any]] = []

        for sess in sessions:
            pub = sess.publish_result
            relation: str | None = None
            created_refs: list[dict[str, Any]] = []
            updated_num: int | None = None
            superseded_num: int | None = None

            if pub is not None:
                updated_num = pub.updated_source_issue
                superseded_num = pub.superseded_source_issue
                if pub.epic_issue is not None:
                    created_refs.append(
                        {
                            "key": pub.epic_issue.key,
                            "number": pub.epic_issue.number,
                            "title": pub.epic_issue.title,
                            "html_url": pub.epic_issue.html_url,
                            "is_epic": True,
                        }
                    )
                for st in pub.story_issues:
                    created_refs.append(
                        {
                            "key": st.key,
                            "number": st.number,
                            "title": st.title,
                            "html_url": st.html_url,
                            "is_epic": False,
                        }
                    )

                if superseded_num == issue_number:
                    relation = "superseded_source"
                elif updated_num == issue_number:
                    relation = "updated_issue"
                elif pub.epic_issue is not None and pub.epic_issue.number == issue_number:
                    relation = "epic"
                elif any(st.number == issue_number for st in pub.story_issues):
                    relation = "created_story"

            if relation is None and sess.source_issue_number == issue_number:
                relation = "source"

            if relation is None:
                continue

            story_refs = [c for c in created_refs if not c["is_epic"]]
            if pub is not None and not pub.dry_run:
                if superseded_num is not None and story_refs:
                    nums = ", ".join(f"#{c['number']}" for c in story_refs[:4])
                    extra_cnt = f" +{len(story_refs) - 4}" if len(story_refs) > 4 else ""
                    summary = f"Split #{superseded_num} into {len(story_refs)} stories ({nums}{extra_cnt})"
                elif updated_num is not None:
                    summary = f"Refined & updated #{updated_num} in place"
                elif story_refs:
                    nums = ", ".join(f"#{c['number']}" for c in story_refs[:4])
                    extra_cnt = f" +{len(story_refs) - 4}" if len(story_refs) > 4 else ""
                    epic_part = f" under Epic #{pub.epic_issue.number}" if pub.epic_issue else ""
                    summary = f"Published {len(story_refs)} stories ({nums}{extra_cnt}){epic_part}"
                else:
                    summary = f"Published refinement session ({sess.mode})"
            elif sess.grounding and sess.grounding.summary:
                summary = " ".join(sess.grounding.summary.split())[:200]
            else:
                summary = f"Refinement session ({sess.mode}) at stage {sess.stage}"

            status = (
                "running"
                if sess.active_stage_running
                else ("error" if sess.last_error else sess.stage)
            )
            matched.append(
                {
                    "session_id": sess.id,
                    "mode": sess.mode,
                    "title": sess.title,
                    "stage": sess.stage,
                    "status": status,
                    "relation": relation,
                    "provider": sess.provider,
                    "model": sess.model,
                    "summary": summary,
                    "source_issue_number": sess.source_issue_number,
                    "created_issues": created_refs,
                    "updated_issue_number": updated_num,
                    "superseded_source_issue": superseded_num,
                    "timestamp": sess.updated_at or sess.created_at,
                    "created_at": sess.created_at,
                }
            )
        return matched

    @staticmethod
    def _build_cross_run_transitions(
        refinement_events: list[dict[str, Any]],
        lifecycle_runs: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        transitions: list[dict[str, Any]] = []

        if refinement_events and lifecycle_runs:
            first_run = lifecycle_runs[0]
            # Prefer the latest published refinement session (else the most recent matching session).
            published = [g for g in refinement_events if g.get("stage") == "published"]
            g_ev = published[-1] if published else refinement_events[-1]
            is_split = bool(
                g_ev.get("superseded_source_issue")
                or len([c for c in g_ev.get("created_issues") or [] if not c.get("is_epic")]) > 1
            )
            if is_split:
                label = f"Refined & split → Run #{first_run['run_index']}"
            elif g_ev.get("updated_issue_number"):
                label = f"Refined & updated → Run #{first_run['run_index']}"
            else:
                label = f"Refined → Run #{first_run['run_index']}"
            transitions.append(
                {
                    "from_type": "refinement",
                    "from_id": str(g_ev["session_id"]),
                    "to_type": "run",
                    "to_id": str(first_run["run_id"]),
                    "kind": "refined",
                    "label": label,
                    "reason": str(g_ev.get("summary") or g_ev.get("title") or ""),
                    "tone": "teal",
                }
            )

        merge_reject_round = 0
        for idx in range(len(lifecycle_runs) - 1):
            prev_run = lifecycle_runs[idx]
            next_run = lifecycle_runs[idx + 1]
            prev_steps = prev_run.get("steps") or []
            next_steps = next_run.get("steps") or []
            prev_status = str(prev_run.get("final_status") or "")
            prev_reason = str(prev_run.get("reason") or "")
            next_idx = int(next_run["run_index"])

            merge_reject_step = next(
                (
                    s
                    for s in reversed(prev_steps)
                    if s.get("stage") == "merge"
                    and str(s.get("decision") or "").lower() == "request_changes"
                ),
                None,
            )
            next_is_merge_only = bool(
                str(next_run.get("run_id") or "").startswith("uat-")
                or (next_steps and all(s.get("stage") == "merge" for s in next_steps))
            )

            kind = "retry"
            tone = "slate"
            label = f"Follow-up → Run #{next_idx}"
            reason = prev_reason

            if merge_reject_step is not None or prev_status == StatusLabel.CHANGES_REQUESTED.value:
                merge_reject_round += 1
                kind = "merge_changes_requested"
                tone = "amber"
                m_round = _UAT_ROUND_RE.search(prev_reason)
                round_text = m_round.group(1) if m_round else str(merge_reject_round)
                if merge_reject_step is not None:
                    label = f"Merge gate requested changes (round {round_text}) → Rework Run #{next_idx}"
                    f_str = format_findings_counts(merge_reject_step.get("findings_counts") or {})
                    step_summary = str(merge_reject_step.get("summary") or "").strip()
                    if f_str and step_summary:
                        reason = f"{f_str} — {step_summary}"
                    elif f_str:
                        reason = f_str
                    elif step_summary:
                        reason = step_summary
                else:
                    label = f"Changes requested → Rework Run #{next_idx}"
            elif next_is_merge_only:
                kind = "merge_gate"
                tone = "cobalt"
                pr_num = prev_run.get("pr_number") or next_run.get("pr_number")
                pr_part = f"PR #{pr_num}" if pr_num else "PR"
                label = f"{pr_part} ready → Merge Gate Run #{next_idx}"
                reason = prev_reason or "Local pipeline passed; invoked Frontier Merge Gate."
            elif prev_status == StatusLabel.NEEDS_HUMAN.value:
                kind = "escalation_retry"
                tone = "crimson"
                lower_r = prev_reason.lower()
                if "token" in lower_r:
                    label = f"Token cap exceeded → Retry Run #{next_idx}"
                elif "cost" in lower_r:
                    label = f"Cost cap exceeded → Retry Run #{next_idx}"
                elif "wall" in lower_r or "timeout" in lower_r:
                    label = f"Time limit exceeded → Retry Run #{next_idx}"
                elif "rework" in lower_r or "stagnat" in lower_r:
                    label = f"Max rework cycles hit → Retry Run #{next_idx}"
                else:
                    label = f"Escalated (needs human) → Retry Run #{next_idx}"
            elif prev_status == StatusLabel.BLOCKED.value:
                kind = "retry"
                tone = "ochre"
                label = f"Unblocked → Retry Run #{next_idx}"
            elif next_run.get("is_rework"):
                kind = "rework"
                tone = "amber"
                label = f"Rework triggered → Rework Run #{next_idx}"
                if not reason:
                    reason = "Re-entered pipeline at Plan on existing PR branch."

            transitions.append(
                {
                    "from_type": "run",
                    "from_id": str(prev_run["run_id"]),
                    "to_type": "run",
                    "to_id": str(next_run["run_id"]),
                    "kind": kind,
                    "label": label,
                    "reason": reason,
                    "tone": tone,
                }
            )

        return transitions

    def get_issue_lifecycle(self, issue_number: int) -> dict[str, Any]:
        """Return complete multi-run lifecycle payload for an issue in the active target_repo."""
        target_repo = self.config.target_repo

        issue: GitHubIssue | None = None
        all_issues: list[GitHubIssue] = []
        open_pr = None
        try:
            issue = self.github.get_issue(issue_number)
        except KeyError:
            issue = None
        except Exception:  # noqa: BLE001
            issue = None

        try:
            all_issues = self.github.list_issues(state="all")
        except Exception:  # noqa: BLE001
            all_issues = []

        try:
            open_pr = self.github.find_open_pr_for_issue(issue_number)
        except Exception:  # noqa: BLE001
            open_pr = None

        audit_runs = self.audit.list_runs_for_issue_chronological(
            issue_number, limit=100, target_repo=target_repo
        )
        refinement_events = self._collect_refinement_events_for_issue(issue_number, target_repo)

        active_snapshot: dict[str, Any] | None = None
        with self._lock:
            for candidate_run in self._active_runs.values():
                if candidate_run.get("issue_number") == issue_number:
                    active_snapshot = self._snapshot_active_run_unlocked(candidate_run)
                    break

        if issue is None and not audit_runs and not refinement_events and active_snapshot is None:
            raise KeyError(f"Issue #{issue_number} not found")

        run_ids_all = [r.run_id for r in audit_runs]
        events_by_run = self.audit.get_role_events_for_runs(run_ids_all)
        router_by_run = self.audit.get_runs_router_decisions_map(run_ids_all)
        lifecycle_runs: list[dict[str, Any]] = []
        all_raw_events: list[dict[str, Any]] = []
        throughput_inputs: list[RunSummary] = list(reversed(audit_runs))

        for idx, run in enumerate(audit_runs, start=1):
            raw_events = events_by_run.get(run.run_id, [])
            all_raw_events.extend(raw_events)
            steps = build_lifecycle_steps(raw_events, load_artifacts=True)
            prov = compute_run_provenance(raw_events)
            rd = router_by_run.get(run.run_id) or (
                run.router_decisions.model_dump() if run.router_decisions is not None else None
            )
            is_live_match = bool(
                active_snapshot is not None and active_snapshot.get("run_id") == run.run_id
            )
            dur = _compute_duration_seconds(
                run.started_at, run.finished_at, is_live=is_live_match
            )
            usage_dict = {
                "prompt_tokens": run.usage.prompt_tokens,
                "cached_tokens": run.usage.cached_tokens,
                "completion_tokens": run.usage.completion_tokens,
                "total_tokens": run.usage.total_tokens,
                "uncached_tokens": run.usage.uncached_tokens,
                "estimated_cost_usd": round(run.usage.estimated_cost_usd, 6),
            }
            lifecycle_runs.append(
                {
                    "run_id": run.run_id,
                    "run_index": idx,
                    "is_rework": run.is_rework,
                    "is_live": is_live_match,
                    "final_status": run.final_status.value,
                    "rework_cycles": run.rework_cycles,
                    "branch_name": run.branch_name,
                    "pr_number": run.pr_number,
                    "pr_url": run.pr_url,
                    "sandbox_backend": run.sandbox_backend or "worktree",
                    "sandbox_services": list(run.sandbox_services),
                    "reason": run.reason,
                    "started_at": run.started_at,
                    "finished_at": run.finished_at,
                    "duration_seconds": dur,
                    "usage": usage_dict,
                    "throughput": run.throughput.model_dump(),
                    "provenance": prov,
                    "router_decisions": rd,
                    "current_stage": None,
                    "current_action": None,
                    "steps": steps,
                }
            )

        # Merge live active_run state into matching run or append as a new live run entry.
        if active_snapshot is not None:
            active_run_id = str(active_snapshot.get("run_id") or f"live-{issue_number}")
            target_entry = next(
                (r for r in lifecycle_runs if r["run_id"] == active_run_id), None
            )
            live_usage_raw = active_snapshot.get("usage") or {}
            live_usage_obj = TokenUsage(
                prompt_tokens=max(0, int(live_usage_raw.get("prompt_tokens") or 0)),
                cached_tokens=max(0, int(live_usage_raw.get("cached_tokens") or 0)),
                completion_tokens=max(0, int(live_usage_raw.get("completion_tokens") or 0)),
                estimated_cost_usd=max(
                    0.0, float(live_usage_raw.get("estimated_cost_usd") or 0.0)
                ),
            )
            live_tp_raw = active_snapshot.get("throughput") or {}
            live_tp_obj = ThroughputStats(
                avg_tokens_per_second=float(live_tp_raw.get("avg_tps") or 0.0),
                max_tokens_per_second=float(live_tp_raw.get("max_tps") or 0.0),
                generation_seconds=float(live_tp_raw.get("generation_seconds") or 0.0),
                timed_completion_tokens=int(live_tp_raw.get("timed_completion_tokens") or 0),
                samples=int(live_tp_raw.get("samples") or 0),
            )
            started_at = str(active_snapshot.get("started_at") or datetime.now(UTC).isoformat())
            live_dur = _compute_duration_seconds(started_at, "", is_live=True)

            # Build combined raw events for live run (DB role_events + any unpersisted live stages)
            existing_raw = list(events_by_run.get(active_run_id, []))
            existing_keys = {
                (int(e.get("iteration") or 0), normalize_lifecycle_stage(str(e.get("role") or "")))
                for e in existing_raw
            }
            extra_live_events: list[dict[str, Any]] = []
            for st_idx, st in enumerate(active_snapshot.get("stages") or [], start=1):
                st_iter = int(st.get("iteration") or st_idx)
                st_role = str(st.get("role") or st.get("stage") or "")
                key = (st_iter, normalize_lifecycle_stage(st_role))
                if key in existing_keys:
                    continue
                st_usage = st.get("usage") if isinstance(st.get("usage"), dict) else {}
                ev_rec = {
                    "id": None,
                    "role": st_role,
                    "model": str(st.get("model") or ""),
                    "iteration": st_iter,
                    "decision": str(st.get("decision") or ""),
                    "prompt_tokens": int(st_usage.get("prompt_tokens") or 0),
                    "cached_tokens": int(st_usage.get("cached_tokens") or 0),
                    "completion_tokens": int(st_usage.get("completion_tokens") or 0),
                    "estimated_cost_usd": float(st_usage.get("estimated_cost_usd") or 0.0),
                    "summary": str(st.get("summary") or ""),
                    "created_at": str(st.get("timestamp") or ""),
                }
                extra_live_events.append(ev_rec)
                existing_keys.add(key)

            all_raw_events.extend(extra_live_events)
            combined_live_raw = [*existing_raw, *extra_live_events]
            live_steps = build_lifecycle_steps(combined_live_raw, load_artifacts=True)

            cur_stage = str(active_snapshot.get("current_stage") or "").strip()
            cur_action = str(active_snapshot.get("current_action") or "").strip()
            if cur_stage and cur_stage != "init":
                norm_cur = normalize_lifecycle_stage(cur_stage)
                active_model = str(active_snapshot.get("active_model") or "")
                tier, eff_role = classify_role_event(cur_stage, active_model)
                if active_snapshot.get("active_tier") in {"local", "frontier", "deterministic"}:
                    tier = active_snapshot["active_tier"]
                last_cycle = int(live_steps[-1]["attempt_cycle"]) if live_steps else 1
                if live_steps and live_steps[-1].get("triggered_loopback") and norm_cur in {
                    "plan",
                    "build",
                    "fallback_unblock",
                }:
                    last_cycle += 1
                live_steps.append(
                    {
                        "event_id": None,
                        "iteration": len(live_steps) + 1,
                        "role": cur_stage,
                        "effective_role": eff_role or norm_cur,
                        "stage": norm_cur,
                        "tier": tier,
                        "model": active_model,
                        "decision": "running",
                        "summary": cur_action or f"Running {norm_cur.replace('_', ' ')}...",
                        "findings_counts": {"critical": 0, "major": 0, "minor": 0},
                        "created_at": str(
                            active_snapshot.get("stage_started_at")
                            or active_snapshot.get("last_activity_at")
                            or started_at
                        ),
                        "uncached_tokens": 0,
                        "estimated_cost_usd": 0.0,
                        "is_live": True,
                        "triggered_loopback": False,
                        "loopback_target": None,
                        "attempt_cycle": last_cycle,
                    }
                )

            live_prov = (
                dict(active_snapshot["provenance"])
                if isinstance(active_snapshot.get("provenance"), dict)
                and (
                    active_snapshot["provenance"].get("local_calls")
                    or active_snapshot["provenance"].get("frontier_calls")
                    or active_snapshot["provenance"].get("used_fallback_unblock")
                )
                else compute_run_provenance(combined_live_raw)
            )
            live_usage_dict = {
                "prompt_tokens": live_usage_obj.prompt_tokens,
                "cached_tokens": live_usage_obj.cached_tokens,
                "completion_tokens": live_usage_obj.completion_tokens,
                "total_tokens": live_usage_obj.total_tokens,
                "uncached_tokens": live_usage_obj.uncached_tokens,
                "estimated_cost_usd": round(live_usage_obj.estimated_cost_usd, 6),
            }

            live_rd = active_snapshot.get("router_decisions")
            if isinstance(live_rd, dict) and not (
                live_rd.get("plan") or live_rd.get("pre_build") or live_rd.get("pre_merge")
            ):
                live_rd = None

            live_iter_summary = (
                str(active_snapshot.get("iteration_summary") or "").strip()
                or build_iteration_summary(active_snapshot)
            )

            if target_entry is not None:
                target_entry["is_live"] = True
                target_entry["final_status"] = StatusLabel.IN_PROGRESS.value
                target_entry["rework_cycles"] = max(
                    int(target_entry.get("rework_cycles") or 0),
                    int(active_snapshot.get("rework_cycles") or 0),
                )
                target_entry["usage"] = live_usage_dict
                target_entry["throughput"] = live_tp_obj.model_dump()
                target_entry["provenance"] = live_prov
                if live_rd is not None:
                    target_entry["router_decisions"] = live_rd
                target_entry["duration_seconds"] = live_dur
                target_entry["current_stage"] = cur_stage or None
                target_entry["current_action"] = cur_action or None
                target_entry["iteration_summary"] = live_iter_summary or None
                target_entry["steps"] = live_steps
                if active_snapshot.get("pr_number") is not None:
                    target_entry["pr_number"] = active_snapshot["pr_number"]
                if active_snapshot.get("pr_url"):
                    target_entry["pr_url"] = str(active_snapshot["pr_url"])
            else:
                lifecycle_runs.append(
                    {
                        "run_id": active_run_id,
                        "run_index": len(lifecycle_runs) + 1,
                        "is_rework": bool(active_snapshot.get("is_rework", False)),
                        "is_live": True,
                        "final_status": StatusLabel.IN_PROGRESS.value,
                        "rework_cycles": int(active_snapshot.get("rework_cycles") or 0),
                        "branch_name": str(active_snapshot.get("branch_name") or ""),
                        "pr_number": active_snapshot.get("pr_number"),
                        "pr_url": str(active_snapshot.get("pr_url") or ""),
                        "sandbox_backend": str(active_snapshot.get("sandbox_backend") or "worktree"),
                        "sandbox_services": list(active_snapshot.get("sandbox_services") or []),
                        "reason": cur_action,
                        "started_at": started_at,
                        "finished_at": "",
                        "duration_seconds": live_dur,
                        "usage": live_usage_dict,
                        "throughput": live_tp_obj.model_dump(),
                        "provenance": live_prov,
                        "router_decisions": live_rd,
                        "current_stage": cur_stage or None,
                        "current_action": cur_action or None,
                        "iteration_summary": live_iter_summary or None,
                        "steps": live_steps,
                    }
                )
                throughput_inputs.insert(
                    0,
                    RunSummary(
                        run_id=active_run_id,
                        target_repo=target_repo,
                        issue_number=issue_number,
                        issue_title=str(active_snapshot.get("issue_title") or ""),
                        is_rework=bool(active_snapshot.get("is_rework", False)),
                        final_status=StatusLabel.IN_PROGRESS,
                        throughput=live_tp_obj,
                        started_at=started_at,
                        finished_at="",
                    ),
                )

        # Rescope lineage (split_from parent + superseded child issues)
        issues_by_num = {i.number: i for i in all_issues if not i.is_pull_request}
        split_from: int | None = None
        if issue is not None:
            meta = parse_issue_metadata(issue)
            split_from = _parse_split_from_value(meta.extra.get("split_from"))
        if split_from is None:
            for g_ev in refinement_events:
                if g_ev.get("relation") == "created_story" and g_ev.get("superseded_source_issue"):
                    split_from = int(g_ev["superseded_source_issue"])
                    break

        active_issue_nums = self.get_in_flight_issues()

        def _child_status_label(known_issue: GitHubIssue | None, num: int) -> str | None:
            if num in active_issue_nums:
                return StatusLabel.IN_PROGRESS.value
            if known_issue is None:
                return None
            lbl = _extract_issue_status_label(known_issue)
            if lbl:
                return lbl
            if known_issue.state == "closed":
                return StatusLabel.DONE.value
            return None

        superseded_by_map: dict[int, dict[str, Any]] = {}
        for other in issues_by_num.values():
            if other.number == issue_number:
                continue
            other_meta = parse_issue_metadata(other)
            if _parse_split_from_value(other_meta.extra.get("split_from")) == issue_number:
                superseded_by_map[other.number] = {
                    "number": other.number,
                    "title": other.title,
                    "state": other.state,
                    "status_label": _child_status_label(other, other.number),
                }
        for g_ev in refinement_events:
            if g_ev.get("superseded_source_issue") == issue_number:
                for ref in g_ev.get("created_issues") or []:
                    if ref.get("is_epic"):
                        continue
                    c_num = int(ref["number"])
                    if c_num not in superseded_by_map:
                        known = issues_by_num.get(c_num)
                        superseded_by_map[c_num] = {
                            "number": c_num,
                            "title": known.title if known else str(ref.get("title") or f"Issue #{c_num}"),
                            "state": known.state if known else "open",
                            "status_label": _child_status_label(known, c_num),
                        }
        for run_item in lifecycle_runs:
            m_child = _RESCOPE_CHILDREN_RE.search(str(run_item.get("reason") or ""))
            if m_child:
                for ref_str in re.findall(r"#(\d+)", m_child.group(1)):
                    c_num = int(ref_str)
                    if c_num != issue_number and c_num not in superseded_by_map:
                        known = issues_by_num.get(c_num)
                        superseded_by_map[c_num] = {
                            "number": c_num,
                            "title": known.title if known else f"Issue #{c_num}",
                            "state": known.state if known else "open",
                            "status_label": _child_status_label(known, c_num),
                        }

        rescope_lineage: dict[str, Any] | None = None
        if split_from is not None or superseded_by_map:
            parent_issue = issues_by_num.get(split_from) if split_from is not None else None
            rescope_lineage = {
                "split_from": split_from,
                "split_from_title": parent_issue.title if parent_issue else None,
                "superseded_by_issues": [
                    superseded_by_map[k] for k in sorted(superseded_by_map.keys())
                ],
                "is_superseded": bool(superseded_by_map),
            }

        # Resolve PR header metadata (number, URL, state)
        pr_number: int | None = None
        pr_url = ""
        pr_state: str | None = None
        if open_pr is not None:
            pr_number = open_pr.number
            pr_url = open_pr.html_url
            pr_state = open_pr.state
        else:
            for r_item in reversed(lifecycle_runs):
                if r_item.get("pr_number") is not None:
                    pr_number = int(r_item["pr_number"])
                    pr_url = str(r_item.get("pr_url") or "")
                    break
            if pr_number is not None:
                in_mem_prs = getattr(self.github, "_prs", None)
                if isinstance(in_mem_prs, dict) and pr_number in in_mem_prs:
                    pr_state = str(in_mem_prs[pr_number].state)
                elif any(
                    r_item.get("final_status") == StatusLabel.DONE.value
                    or "merged pr" in str(r_item.get("reason") or "").lower()
                    for r_item in lifecycle_runs
                ):
                    pr_state = "merged"
                elif issue is not None and issue.state == "closed":
                    pr_state = (
                        "merged"
                        if _extract_issue_status_label(issue) == StatusLabel.DONE.value
                        or not (rescope_lineage and rescope_lineage["is_superseded"])
                        else "closed"
                    )
                else:
                    pr_state = "open"

        # Aggregate issue-level usage, rework, duration, throughput, and provenance.
        agg_prompt = sum(int(r["usage"]["prompt_tokens"]) for r in lifecycle_runs)
        agg_cached = sum(int(r["usage"]["cached_tokens"]) for r in lifecycle_runs)
        agg_comp = sum(int(r["usage"]["completion_tokens"]) for r in lifecycle_runs)
        agg_cost = round(sum(float(r["usage"]["estimated_cost_usd"]) for r in lifecycle_runs), 6)
        agg_usage = {
            "prompt_tokens": agg_prompt,
            "cached_tokens": agg_cached,
            "completion_tokens": agg_comp,
            "total_tokens": agg_prompt + agg_comp,
            "uncached_tokens": max(0, agg_prompt - agg_cached) + agg_comp,
            "estimated_cost_usd": agg_cost,
        }
        agg_provenance = compute_run_provenance(all_raw_events)
        if active_snapshot is not None and lifecycle_runs and lifecycle_runs[-1].get("is_live"):
            live_prov_last = lifecycle_runs[-1].get("provenance") or {}
            if live_prov_last.get("used_fallback_unblock"):
                agg_provenance["used_fallback_unblock"] = True
                agg_provenance["badge"] = "frontier_unblocked"
            if live_prov_last.get("used_adversarial_security"):
                agg_provenance["used_adversarial_security"] = True
                if agg_provenance["badge"] == "local_only":
                    agg_provenance["badge"] = "frontier_security_audited"

        agg_throughput = self.audit.aggregate_throughput(throughput_inputs)
        total_rework_cycles = sum(int(r["rework_cycles"]) for r in lifecycle_runs)
        total_duration_seconds = round(
            sum(float(r["duration_seconds"]) for r in lifecycle_runs), 1
        )

        transitions = self._build_cross_run_transitions(refinement_events, lifecycle_runs)

        issue_title = (
            issue.title
            if issue is not None
            else (
                str(active_snapshot.get("issue_title") or "")
                if active_snapshot is not None
                else (
                    str(lifecycle_runs[-1].get("issue_title") or "")
                    if lifecycle_runs and lifecycle_runs[-1].get("issue_title")
                    else (audit_runs[-1].issue_title if audit_runs else f"Issue #{issue_number}")
                )
            )
        )
        if not issue_title and audit_runs:
            issue_title = audit_runs[-1].issue_title
        if not issue_title and refinement_events:
            issue_title = str(refinement_events[-1].get("title") or f"Issue #{issue_number}")

        status_label = _extract_issue_status_label(issue)
        if status_label is None and lifecycle_runs:
            status_label = str(lifecycle_runs[-1]["final_status"])

        latest_router_decisions: dict[str, Any] | None = None
        for r_item in reversed(lifecycle_runs):
            rd_item = r_item.get("router_decisions")
            if isinstance(rd_item, dict) and (
                rd_item.get("plan") or rd_item.get("pre_build") or rd_item.get("pre_merge")
            ):
                latest_router_decisions = rd_item
                break

        return {
            "target_repo": target_repo,
            "issue_number": issue_number,
            "issue_title": issue_title,
            "issue_state": issue.state if issue is not None else "unknown",
            "issue_url": issue.html_url if issue is not None else "",
            "status_label": status_label,
            "pr_number": pr_number,
            "pr_url": pr_url,
            "pr_state": pr_state,
            "total_runs": len(lifecycle_runs),
            "total_rework_cycles": total_rework_cycles,
            "total_duration_seconds": total_duration_seconds,
            "has_live_run": any(bool(r.get("is_live")) for r in lifecycle_runs),
            "usage": agg_usage,
            "throughput": (
                {"issue_number": issue_number, **agg_throughput}
                if agg_throughput is not None
                else None
            ),
            "provenance": agg_provenance,
            "router_decisions": latest_router_decisions,
            "refinement_events": refinement_events,
            "rescope_lineage": rescope_lineage,
            "runs": lifecycle_runs,
            "transitions": transitions,
        }

    # ------------------------------------------------------------------
    # Multi-repository discovery, settings, and switching
    # ------------------------------------------------------------------

    def _save_ui_settings_unlocked(self) -> None:
        if self.demo_mode:
            return
        self._settings_store.save(
            {
                "repos_dir": str(self._repos_dir) if self._repos_dir is not None else None,
                "active_repo": self.config.target_repo,
                "active_default_branch": self.config.default_branch,
                "active_profile": self.config.active_profile,
                "custom_repos": list(self._custom_repos),
                "notifications": self.config.notifications.model_dump(mode="json"),
                "factory_health_dismissals": {
                    rk: dict(mapping) for rk, mapping in self._health_dismissals.items()
                },
            }
        )

    def switch_profile(self, profile: str) -> dict[str, Any]:
        cleaned = profile.strip()
        if cleaned not in self.config.profiles:
            raise ValueError(
                f"Unknown profile '{cleaned}'. Available: {', '.join(sorted(self.config.profiles))}"
            )
        daemon_snapshot: dict[str, Any] | None = None
        with self._lock:
            if self._worker_running:
                raise RuntimeError(
                    "Cannot switch model profile while a pipeline run is actively executing."
                )
            self.config.active_profile = cleaned
            self._daemon_state["profile"] = cleaned
            if self._daemon_state["running"]:
                daemon_snapshot = dict(self._daemon_state)
            self._save_ui_settings_unlocked()

        overview = self.get_overview()
        self.push_log(
            level="info",
            logger_name="vibefab.ui",
            message=f"Switched active model profile to '{cleaned}'.",
        )
        now_iso = datetime.now(UTC).isoformat()
        if daemon_snapshot is not None:
            self.broadcast(
                {
                    "type": "daemon_state",
                    "daemon": daemon_snapshot,
                    "timestamp": now_iso,
                }
            )
        self.broadcast(
            {
                "type": "profile_switched",
                "active_profile": cleaned,
                "overview": overview,
                "timestamp": now_iso,
            }
        )
        return overview

    def list_repos(self) -> dict[str, Any]:
        with self._lock:
            repos_dir = self._repos_dir
            active_repo = self.config.target_repo
            active_branch = self.config.default_branch
            initial_repo = self._initial_target_repo
            initial_branch = self._initial_default_branch
            custom_repos = list(self._custom_repos)

        merged: dict[str, dict[str, Any]] = {}

        # 1. Local checkouts discovered under repos_dir
        if repos_dir is not None and not self.demo_mode:
            for item in scan_local_repos(repos_dir):
                key = item["full_name"].lower()
                merged[key] = item

        # 2. Initial repo from factory.yml
        if initial_repo:
            key = initial_repo.lower()
            if key not in merged:
                merged[key] = {
                    "full_name": initial_repo,
                    "default_branch": initial_branch,
                    "source": "config",
                    "local_path": None,
                    "has_factory_yml": False,
                    "has_agents_md": False,
                }

        # 3. Saved custom/GitHub repos
        for entry in custom_repos:
            full_name = str(entry.get("full_name") or "").strip()
            if not full_name:
                continue
            key = full_name.lower()
            if key not in merged:
                merged[key] = {
                    "full_name": full_name,
                    "default_branch": str(entry.get("default_branch") or "main"),
                    "source": str(entry.get("source") or "custom"),
                    "local_path": None,
                    "has_factory_yml": False,
                    "has_agents_md": False,
                }

        # Ensure currently active repo is always present in list
        if active_repo and active_repo.lower() not in merged:
            merged[active_repo.lower()] = {
                "full_name": active_repo,
                "default_branch": active_branch,
                "source": "config",
                "local_path": None,
                "has_factory_yml": False,
                "has_agents_md": False,
            }

        repo_list = []
        for item in sorted(merged.values(), key=lambda r: r["full_name"].lower()):
            is_active = item["full_name"].lower() == active_repo.lower()
            is_custom = any(
                str(c.get("full_name", "")).lower() == item["full_name"].lower()
                for c in custom_repos
            )
            repo_list.append(
                {
                    **item,
                    "active": is_active,
                    "removable": is_custom and not is_active,
                }
            )

        return {
            "repos_dir": str(repos_dir) if repos_dir is not None else None,
            "repos_dir_exists": bool(repos_dir is not None and repos_dir.expanduser().is_dir()),
            "active_repo": active_repo,
            "default_branch": active_branch,
            "repos": repo_list,
        }

    def list_github_repos(self) -> list[dict[str, Any]]:
        if self.demo_mode:
            return [
                {
                    "full_name": "acme/payment-gateway",
                    "default_branch": "main",
                    "private": False,
                    "description": "Demo sandbox repository",
                    "updated_at": datetime.now(UTC).isoformat(),
                    "html_url": "https://github.com/acme/payment-gateway",
                    "source": "github_app",
                }
            ]
        return fetch_github_user_repos(
            api_base=self.config.github.api_base,
            auth=self.github_auth,
        )

    def update_repos_dir(self, repos_dir: str | None) -> dict[str, Any]:
        if self.demo_mode:
            raise RuntimeError("Repository directory settings are disabled in --demo mode.")
        cleaned = (repos_dir or "").strip()
        resolved: Path | None = None
        if cleaned:
            candidate = Path(cleaned).expanduser().resolve()
            if not candidate.is_dir():
                raise ValueError(f"Directory does not exist: {candidate}")
            resolved = candidate
        with self._lock:
            self._repos_dir = resolved
            self.config.repos_dir = resolved
            self._save_ui_settings_unlocked()
        result = self.list_repos()
        self.push_log(
            level="info",
            logger_name="vibefab.ui",
            message=(
                f"Configured repos_dir={resolved} ({len(result['repos'])} repo(s) available)."
                if resolved
                else "Cleared repos_dir setting."
            ),
        )
        self.broadcast(
            {
                "type": "repos_updated",
                "repos": result,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return result

    def add_custom_repo(
        self,
        full_name: str,
        default_branch: str = "main",
        activate: bool = True,
        source: str = "custom",
    ) -> dict[str, Any]:
        if self.demo_mode:
            raise RuntimeError("Adding repositories is disabled in --demo mode.")
        canonical = validate_repo_full_name(full_name)
        branch = (default_branch or "main").strip() or "main"
        with self._lock:
            exists = any(
                str(c.get("full_name", "")).lower() == canonical.lower()
                for c in self._custom_repos
            )
            if not exists:
                self._custom_repos.append(
                    {
                        "full_name": canonical,
                        "default_branch": branch,
                        "source": source,
                    }
                )
            self._save_ui_settings_unlocked()
        if activate:
            return self.switch_repo(canonical, default_branch=branch)
        result = self.list_repos()
        self.broadcast(
            {
                "type": "repos_updated",
                "repos": result,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return result

    def remove_custom_repo(self, full_name: str) -> dict[str, Any]:
        if self.demo_mode:
            raise RuntimeError("Removing repositories is disabled in --demo mode.")
        canonical = validate_repo_full_name(full_name)
        with self._lock:
            if canonical.lower() == self.config.target_repo.lower():
                raise RuntimeError("Cannot remove the currently active repository.")
            self._custom_repos = [
                c
                for c in self._custom_repos
                if str(c.get("full_name", "")).lower() != canonical.lower()
            ]
            self._save_ui_settings_unlocked()
        result = self.list_repos()
        self.broadcast(
            {
                "type": "repos_updated",
                "repos": result,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return result

    def switch_repo(
        self,
        full_name: str,
        default_branch: str | None = None,
    ) -> dict[str, Any]:
        if self.demo_mode:
            raise RuntimeError("Switching repositories is disabled in --demo mode.")
        canonical = validate_repo_full_name(full_name)

        # Look up known default branch from discovered/saved repos if caller omitted it.
        known = {r["full_name"].lower(): r for r in self.list_repos()["repos"]}
        known_entry = known.get(canonical.lower())
        resolved_branch = (
            (default_branch or "").strip()
            or (str(known_entry.get("default_branch") or "main") if known_entry else "main")
        )

        daemon_was_running = False
        with self._lock:
            if self._worker_running:
                raise RuntimeError(
                    "Cannot switch repositories while a pipeline run is actively executing."
                )
            daemon_was_running = bool(self._daemon_state["running"])

        if daemon_was_running:
            self.stop_daemon()

        with self._lock:
            old_client = self._github_instance
            if isinstance(old_client, RestGitHubClient):
                with contextlib.suppress(Exception):
                    old_client.close()
            self._github_instance = None
            self.config.target_repo = canonical
            self.config.default_branch = resolved_branch
            # Also clear single-repo clone URL override when switching to a different repo.
            if canonical.lower() != self._initial_target_repo.lower():
                self.config.repo_clone_url = None
            else:
                self.config.repo_clone_url = self._initial_clone_url
            self._invalidate_board_cache_unlocked(clear_stale=True)
            self._last_error = None
            recent = self.audit.list_runs(limit=1, target_repo=canonical)
            self._last_run = self._hydrate_last_run_summary(recent[0]) if recent else None
            self._save_ui_settings_unlocked()

        created_labels: list[str] = []
        try:
            created_labels = ensure_default_labels_best_effort(
                self.github,
                repo_name=canonical,
            )
        except Exception as label_exc:  # noqa: BLE001
            logger.debug("Best-effort label bootstrap skipped on repo switch: %s", label_exc)

        label_note = (
            f" Bootstrapped {len(created_labels)} missing VibeFab label(s)."
            if created_labels
            else ""
        )
        self.push_log(
            level="info",
            logger_name="vibefab.ui",
            message=(
                f"Switched active repository to {canonical} (branch={resolved_branch})"
                + (" — daemon paused." if daemon_was_running else ".")
                + label_note
            ),
        )
        result = self.list_repos()
        self.broadcast(
            {
                "type": "repo_switched",
                "target_repo": canonical,
                "default_branch": resolved_branch,
                "repos": result,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        self._broadcast_board_updated(immediate=True)
        return result

    # ------------------------------------------------------------------
    # Execution controls
    # ------------------------------------------------------------------

    def _build_run_config(self, profile: str | None) -> FactoryConfig:
        cfg = self.config.model_copy(deep=True)
        if profile:
            if profile not in cfg.profiles:
                raise ValueError(
                    f"Unknown profile '{profile}'. Available: {', '.join(sorted(cfg.profiles))}"
                )
            cfg.active_profile = profile
        return cfg

    def _execute_sync(
        self,
        issue_number: int | None,
        force_rework: bool,
        profile: str | None,
        *,
        allow_unready: bool = False,
        run_id: str | None = None,
        cancel_event: threading.Event | None = None,
        resume_metadata: dict[str, Any] | None = None,
        slot_id: str | None = None,
    ) -> RunSummary | None:
        cfg = self._build_run_config(profile)
        observed_run_id: list[str] = [str(run_id or (resume_metadata or {}).get("run_id") or "")]

        def _event_wrapper(ev: dict[str, Any]) -> None:
            if ev.get("run_id") and not observed_run_id[0]:
                observed_run_id[0] = str(ev["run_id"])
                if slot_id:
                    with self._lock:
                        slot = self._active_worker_slots.get(slot_id)
                        if slot is not None and not slot.get("run_id"):
                            slot["run_id"] = observed_run_id[0]
            if ev.get("type") == "run_started" and "profile" not in ev:
                ev = {**ev, "profile": cfg.active_profile}
            self.handle_pipeline_event(ev)

        if self._custom_runner is not None:
            raw_turn_cp = (resume_metadata or {}).get("turn_checkpoint")
            if raw_turn_cp is None and observed_run_id[0] and resume_metadata is not None:
                raw_turn_cp = self._pause_store.load_turn_checkpoint(observed_run_id[0])
            custom_resume_box = (
                ResumeCheckpointBox(raw_turn_cp) if isinstance(raw_turn_cp, dict) else None
            )

            def _save_custom_pause(
                parked_stage: str,
                parked_detail: str,
                turn_cp: dict[str, Any] | None,
            ) -> None:
                eff_rid = observed_run_id[0] or (
                    f"issue-{issue_number}" if issue_number is not None else f"custom-{slot_id or 'run'}"
                )
                self._pause_store.upsert_paused_run(
                    eff_rid,
                    {
                        "kind": "issue",
                        "target_repo": cfg.target_repo,
                        "issue_number": issue_number,
                        "is_rework": bool(force_rework),
                        "profile": cfg.active_profile,
                        "stage": parked_stage,
                        "detail": parked_detail,
                        "paused_at": datetime.now(UTC).isoformat(),
                        "individually_paused": self._pause_controller.is_run_individually_paused(
                            eff_rid
                        ),
                    },
                    turn_checkpoint=turn_cp,
                )

            suspended_custom = False
            try:
                with run_execution_control(
                    run_id=observed_run_id[0] or None,
                    issue_number=issue_number,
                    pause_controller=self._pause_controller,
                    cancel_event=cancel_event,
                    on_event=_event_wrapper,
                    checkpoint_saver=_save_custom_pause,
                    resume_checkpoint=custom_resume_box,
                ):
                    return self._custom_runner(
                        issue_number, force_rework, cfg.active_profile, _event_wrapper
                    )
            except RunSuspendedError:
                suspended_custom = True
                raise
            finally:
                if not suspended_custom and observed_run_id[0]:
                    self._pause_store.remove_paused_run(observed_run_id[0])

        if self._orchestrator_factory is not None:
            orchestrator = self._orchestrator_factory(cfg, _event_wrapper)
            if hasattr(orchestrator, "pause_controller"):
                orchestrator.pause_controller = self._pause_controller
            if hasattr(orchestrator, "pause_store"):
                orchestrator.pause_store = self._pause_store
        else:
            orchestrator = FactoryOrchestrator(
                config=cfg,
                github=self.github,
                audit=self.audit,
                on_event=_event_wrapper,
                auth=self.github_auth,
                notifications=self.notifications,
                coordinator=self._coordinator,
                hw_controller=self._hw_controller,
                in_flight_issues_provider=self.get_in_flight_issues,
                pause_controller=self._pause_controller,
                pause_store=self._pause_store,
            )

        if issue_number is not None:
            return orchestrator.run_issue(
                issue_number,
                force_rework=force_rework,
                allow_unready=(allow_unready or resume_metadata is not None),
                run_id=run_id,
                cancel_event=cancel_event,
                resume_metadata=resume_metadata,
            )
        return orchestrator.run_next()

    def _broadcast_worker_state(self) -> None:
        with self._lock:
            is_running = bool(self._active_worker_slots or self._active_runs)
            self._worker_running = is_running
            active_count = len(self._active_runs)
            max_parallel = self.config.parallel.effective_max_parallel
            daemon_running = bool(self._daemon_state.get("running"))
            scheduler_status = (
                self._hw_controller.evaluate(
                    self._active_worker_snapshots_unlocked(),
                    sample_if_empty=False,
                ).model_dump()
                if daemon_running
                else None
            )
            active_run_ids = list(self._active_runs.keys())
            active_ids = self._collect_active_run_ids_unlocked()
            pause_state = self._pause_controller.snapshot(active_run_ids=active_ids)
        self.broadcast(
            {
                "type": "worker_state",
                "worker_state": "running" if is_running else "idle",
                "pause": pause_state,
                "active_runs_count": active_count,
                "active_run_ids": active_run_ids,
                "max_parallel_issues": max_parallel,
                "scheduler_status": scheduler_status,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )

    def _launch_single_run(
        self,
        *,
        issue_number: int | None,
        force_rework: bool = False,
        profile: str | None = None,
        allow_unready: bool = False,
        from_daemon: bool = False,
        initial_stage: str = "workspace_prep",
        initial_tier: str | None = None,
        run_id_override: str | None = None,
        resume_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._pause_controller.is_paused:
            raise RuntimeError("Factory is paused — resume the factory before starting new work.")
        # Validate profile and issue readiness upfront before spawning worker thread.
        cfg = self._build_run_config(profile)
        if issue_number is not None and (
            self._custom_runner is None or self._github_instance is not None
        ):
            issue = self.github.get_issue(issue_number)
            validate_direct_run_eligibility(
                issue,
                allow_unready=(allow_unready or resume_metadata is not None),
            )

        slot_id = f"slot-{uuid.uuid4().hex[:8]}"
        pre_run_id: str | None = run_id_override
        if pre_run_id is None and issue_number is not None and self._custom_runner is None:
            pre_run_id = (
                f"issue-{issue_number}-"
                f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-"
                f"{uuid.uuid4().hex[:6]}"
            )
        cancel_ev = threading.Event()
        max_parallel = cfg.parallel.effective_max_parallel

        with self._lock:
            if self._pause_controller.is_paused:
                raise RuntimeError(
                    "Factory is paused — resume the factory before starting new work."
                )
            daemon_running = bool(self._daemon_state.get("running"))
            if from_daemon and (not daemon_running or self._daemon_stop.is_set()):
                raise RuntimeError("Daemon is not running; refusing scheduled dispatch.")
            if issue_number is not None:
                for slot in self._active_worker_slots.values():
                    if slot.get("issue_number") == issue_number:
                        raise RuntimeError(
                            f"Factory worker is already running issue #{issue_number}"
                        )
                for run_obj in self._active_runs.values():
                    if run_obj.get("issue_number") == issue_number:
                        raise RuntimeError(
                            f"Factory worker is already running issue #{issue_number}"
                        )
            active_slot_count = self._occupied_parallel_slots_unlocked()
            if active_slot_count >= max_parallel:
                if max_parallel == 1 and self._active_run is not None:
                    msg = f"Factory worker is already running issue #{self._active_run['issue_number']}"
                else:
                    msg = (
                        f"Factory worker pool is at capacity "
                        f"({active_slot_count}/{max_parallel} active runs)"
                    )
                raise RuntimeError(msg)
            self._active_worker_slots[slot_id] = {
                "slot_id": slot_id,
                "issue_number": issue_number,
                "run_id": pre_run_id,
                "cancel_event": cancel_ev,
                "initial_stage": initial_stage,
                "initial_tier": initial_tier,
                "from_daemon": from_daemon,
            }
            self._worker_running = True
            self._last_error = None
            if daemon_running:
                self._ensure_stats_sampler_unlocked()

        if daemon_running:
            self._hw_controller.record_dispatch(is_local_llm=(initial_tier != "frontier"))
        self._broadcast_worker_state()

        def _worker() -> None:
            suspended = False
            try:
                with run_log_context(run_id=pre_run_id, issue_number=issue_number):
                    summary = self._execute_sync(
                        issue_number=issue_number,
                        force_rework=force_rework,
                        profile=cfg.active_profile,
                        allow_unready=(allow_unready or resume_metadata is not None),
                        run_id=pre_run_id,
                        cancel_event=cancel_ev,
                        resume_metadata=resume_metadata,
                        slot_id=slot_id,
                    )
                if summary is None:
                    self.push_log(
                        level="info",
                        logger_name="vibefab.ui",
                        message="No eligible issues found in queue.",
                    )
                else:
                    if summary.final_status == StatusLabel.DONE:
                        self._resolve_system_audit_findings_for_done_issue(
                            summary.target_repo or self.config.target_repo,
                            summary.issue_number,
                        )
                    if from_daemon:
                        with self._lock:
                            self._daemon_state["completed_runs"] += 1
                        try:
                            self._maybe_auto_trigger_system_audit(summary)
                        except Exception as audit_exc:  # noqa: BLE001
                            logger.warning(
                                "Web UI daemon system audit auto-trigger failed: %s",
                                audit_exc,
                            )
            except RunSuspendedError:
                suspended = True
                logger.info(
                    "Factory run %s (issue #%s) suspended cleanly for server restart.",
                    pre_run_id or slot_id,
                    issue_number,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Factory run failed: %s", exc)
                failed_run_id = ""
                failed_issue_num: int | None = issue_number
                prev_active: dict[str, Any] = {}
                with self._lock:
                    slot_info = self._active_worker_slots.get(slot_id) or {}
                    failed_run_id = str(slot_info.get("run_id") or pre_run_id or "")
                    if failed_run_id and failed_run_id in self._active_runs:
                        prev_active = dict(self._active_runs.pop(failed_run_id))
                        self._run_metrics.pop(failed_run_id, None)
                    elif issue_number is not None:
                        for rid, run_obj in list(self._active_runs.items()):
                            if run_obj.get("issue_number") == issue_number:
                                failed_run_id = rid
                                prev_active = dict(self._active_runs.pop(rid))
                                self._run_metrics.pop(rid, None)
                                break
                    elif len(self._active_runs) == 1:
                        only_rid = next(iter(self._active_runs.keys()))
                        failed_run_id = only_rid
                        prev_active = dict(self._active_runs.pop(only_rid))
                        self._run_metrics.pop(only_rid, None)
                    self._active_run = next(iter(self._active_runs.values()), None)
                    self._last_error = str(exc)
                    if isinstance(prev_active.get("issue_number"), int):
                        failed_issue_num = int(prev_active["issue_number"])
                self.broadcast(
                    {
                        "type": "run_error",
                        "run_id": failed_run_id or None,
                        "issue_number": failed_issue_num,
                        "error": str(exc),
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                self.notifications.notify_run_error(
                    str(exc),
                    target_repo=self.config.target_repo,
                    issue_number=failed_issue_num,
                    issue_title=str(prev_active.get("issue_title") or ""),
                    run_id=failed_run_id,
                )
            finally:
                with self._lock:
                    slot_info = self._active_worker_slots.pop(slot_id, {})
                    stale_rid = str(slot_info.get("run_id") or pre_run_id or "")
                    if stale_rid and stale_rid in self._active_runs:
                        self._active_runs.pop(stale_rid, None)
                        self._run_metrics.pop(stale_rid, None)
                    self._active_run = next(iter(self._active_runs.values()), None)
                    self._worker_running = bool(self._active_worker_slots or self._active_runs)
                    self._invalidate_board_cache_unlocked()
                if not suspended and stale_rid:
                    self._pause_store.remove_paused_run(stale_rid)
                    self._pause_controller.clear_run_pause(stale_rid)
                if not suspended:
                    self._broadcast_worker_state()
                    self._broadcast_board_updated()
                    self._daemon_wake.set()

        thread = threading.Thread(
            target=_worker,
            name=f"factory-ui-worker-{issue_number or slot_id}",
            daemon=True,
        )
        with self._lock:
            if slot_id in self._active_worker_slots:
                self._active_worker_slots[slot_id]["thread"] = thread
        self._worker_thread = thread
        thread.start()
        return {
            "started": True,
            "run_id": pre_run_id,
            "issue_number": issue_number,
            "force_rework": force_rework,
            "profile": cfg.active_profile,
        }

    def start_run_next(self, profile: str | None = None) -> dict[str, Any]:
        return self._launch_single_run(issue_number=None, force_rework=False, profile=profile)

    def start_run_issue(
        self,
        issue_number: int,
        force_rework: bool = False,
        profile: str | None = None,
        allow_unready: bool = False,
    ) -> dict[str, Any]:
        return self._launch_single_run(
            issue_number=issue_number,
            force_rework=force_rework,
            profile=profile,
            allow_unready=allow_unready,
        )

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        """Request cooperative cancellation of a single active or durably paused run by `run_id`."""
        rid = (run_id or "").strip()
        if not rid:
            raise KeyError("Missing run_id")

        suspended_meta: dict[str, Any] | None = None
        cancelled = False
        issue_num: int | None = None
        with self._lock:
            if rid in self._suspended_runs:
                suspended_meta = self._suspended_runs.pop(rid)
                self._active_runs.pop(rid, None)
                self._run_metrics.pop(rid, None)
                self._active_run = next(iter(self._active_runs.values()), None)
                self._worker_running = bool(self._active_worker_slots or self._active_runs)
                self._invalidate_board_cache_unlocked()
                raw_num = suspended_meta.get("issue_number")
                if isinstance(raw_num, int):
                    issue_num = raw_num
                cancelled = True
            else:
                for slot in self._active_worker_slots.values():
                    if slot.get("run_id") == rid:
                        ev = slot.get("cancel_event")
                        if isinstance(ev, threading.Event):
                            ev.set()
                            cancelled = True
                        raw_num = slot.get("issue_number")
                        if isinstance(raw_num, int):
                            issue_num = raw_num
                        break
                if rid in self._active_runs:
                    run_obj = self._active_runs[rid]
                    if issue_num is None and isinstance(run_obj.get("issue_number"), int):
                        issue_num = int(run_obj["issue_number"])
                    run_obj["current_action"] = "Cancelling run (stopping at next safe checkpoint)..."
                    run_obj["last_activity_at"] = datetime.now(UTC).isoformat()
                    if not cancelled:
                        # Try matching by issue_number on slot when run_id wasn't pre-assigned
                        for slot in self._active_worker_slots.values():
                            if issue_num is not None and slot.get("issue_number") == issue_num:
                                ev = slot.get("cancel_event")
                                if isinstance(ev, threading.Event):
                                    ev.set()
                                    cancelled = True
                                break

        if not cancelled:
            raise KeyError(f"Active run '{rid}' not found")

        if suspended_meta is not None:
            self._pause_controller.clear_run_pause(rid)
            self._pause_store.remove_paused_run(rid)
            if (
                issue_num is not None
                and str(suspended_meta.get("kind") or "issue") == "issue"
                and not self.demo_mode
            ):
                restore_status = (
                    StatusLabel.CHANGES_REQUESTED
                    if bool(suspended_meta.get("is_rework", False))
                    else StatusLabel.READY
                )
                try:
                    self.github.set_status_label(issue_num, restore_status)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Could not restore status label on cancelled paused issue #%d: %s",
                        issue_num,
                        exc,
                    )
            wt_raw = str(suspended_meta.get("worktree_path") or "").strip()
            if wt_raw:
                wt_path = Path(wt_raw)
                if wt_path.exists():
                    try:
                        from vibefab.workspace.git_worktree import _force_rmtree

                        base_clone = wt_path.parent.parent / "repo"
                        if (base_clone / ".git").exists():
                            subprocess.run(
                                ["git", "worktree", "remove", "--force", str(wt_path)],
                                cwd=str(base_clone),
                                capture_output=True,
                                text=True,
                                check=False,
                                timeout=30,
                            )
                        if wt_path.exists():
                            _force_rmtree(wt_path)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Could not remove worktree %s for cancelled paused run %s: %s",
                            wt_path,
                            rid,
                            exc,
                        )
            self.push_log(
                level="warning",
                logger_name="vibefab.ui",
                message=f"Cancelled persisted paused run {rid}.",
                run_id=rid,
                issue_number=issue_num,
            )
            self._broadcast_pause_state()
            self._broadcast_worker_state()
            self._broadcast_board_updated()
            self._daemon_wake.set()
            return {"cancelled": True, "run_id": rid, "issue_number": issue_num}

        self._pause_controller.clear_run_pause(rid)
        self._pause_controller.wake_all()
        self.push_log(
            level="warning",
            logger_name="vibefab.ui",
            message=f"Cancellation requested for run {rid}.",
            run_id=rid,
            issue_number=issue_num,
        )
        return {"cancelled": True, "run_id": rid, "issue_number": issue_num}

    def start_run_uat(
        self,
        issue_number: int,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        skill: str | None = None,
        auto_merge: bool | None = None,
        from_daemon: bool = False,
        run_id_override: str | None = None,
        resume_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        slot_id = f"uat-slot-{uuid.uuid4().hex[:8]}"
        cancel_ev = threading.Event()
        max_parallel = self.config.parallel.effective_max_parallel

        with self._lock:
            if self._pause_controller.is_paused:
                raise RuntimeError(
                    "Factory is paused — resume the factory before starting new work."
                )
            daemon_running = bool(self._daemon_state.get("running"))
            if from_daemon and (not daemon_running or self._daemon_stop.is_set()):
                raise RuntimeError("Daemon is not running; refusing scheduled UAT dispatch.")
            for slot in self._active_worker_slots.values():
                if slot.get("issue_number") == issue_number:
                    raise RuntimeError(
                        f"Factory worker is already running issue #{issue_number}"
                    )
            for run_obj in self._active_runs.values():
                if run_obj.get("issue_number") == issue_number:
                    raise RuntimeError(
                        f"Factory worker is already running issue #{issue_number}"
                    )
            active_slot_count = self._occupied_parallel_slots_unlocked()
            if active_slot_count >= max_parallel:
                if max_parallel == 1 and self._active_run is not None:
                    msg = f"Factory worker is already running issue #{self._active_run['issue_number']}"
                else:
                    msg = (
                        f"Factory worker pool is at capacity "
                        f"({active_slot_count}/{max_parallel} active runs)"
                    )
                raise RuntimeError(msg)
            self._active_worker_slots[slot_id] = {
                "slot_id": slot_id,
                "issue_number": issue_number,
                "run_id": run_id_override,
                "cancel_event": cancel_ev,
                "initial_stage": "merge",
                "initial_tier": "frontier",
                "from_daemon": from_daemon,
            }
            self._worker_running = True
            self._last_error = None
            if daemon_running:
                self._ensure_stats_sampler_unlocked()

        if daemon_running:
            self._hw_controller.record_dispatch(is_local_llm=False)
        self._broadcast_worker_state()

        def _uat_worker() -> None:
            suspended = False
            try:
                cfg = self.config.model_copy(deep=True)

                def _event_wrapper(ev: dict[str, Any]) -> None:
                    if ev.get("type") == "run_started" and ev.get("run_id"):
                        with self._lock:
                            slot = self._active_worker_slots.get(slot_id)
                            if slot is not None:
                                slot["run_id"] = str(ev["run_id"])
                    self.handle_pipeline_event(ev)

                with (
                    run_log_context(run_id=run_id_override, issue_number=issue_number),
                    run_execution_control(
                        run_id=run_id_override,
                        issue_number=issue_number,
                        pause_controller=self._pause_controller,
                        cancel_event=cancel_ev,
                        on_event=_event_wrapper,
                    ),
                ):
                    if self._custom_uat_runner is not None:
                        summary = self._custom_uat_runner(
                            issue_number,
                            provider,
                            model,
                            effort,
                            skill,
                            auto_merge,
                            _event_wrapper,
                        )
                    else:
                        if self._orchestrator_factory is not None:
                            orchestrator = self._orchestrator_factory(cfg, _event_wrapper)
                            if hasattr(orchestrator, "pause_controller"):
                                orchestrator.pause_controller = self._pause_controller
                            if hasattr(orchestrator, "pause_store"):
                                orchestrator.pause_store = self._pause_store
                        else:
                            orchestrator = FactoryOrchestrator(
                                config=cfg,
                                github=self.github,
                                audit=self.audit,
                                on_event=_event_wrapper,
                                auth=self.github_auth,
                                notifications=self.notifications,
                                coordinator=self._coordinator,
                                hw_controller=self._hw_controller,
                                in_flight_issues_provider=self.get_in_flight_issues,
                                pause_controller=self._pause_controller,
                                pause_store=self._pause_store,
                            )
                        summary = orchestrator.run_uat(
                            issue_number,
                            provider=provider,
                            model=model,
                            effort=effort,
                            skill=skill,
                            auto_merge=auto_merge,
                            run_id=run_id_override,
                            cancel_event=cancel_ev,
                            resume_metadata=resume_metadata,
                        )
                if isinstance(summary, RunSummary):
                    if summary.final_status == StatusLabel.DONE:
                        self._resolve_system_audit_findings_for_done_issue(
                            summary.target_repo or self.config.target_repo,
                            summary.issue_number,
                        )
                    if from_daemon:
                        with self._lock:
                            self._daemon_state["completed_runs"] += 1
                        try:
                            self._maybe_auto_trigger_system_audit(summary)
                        except Exception as audit_exc:  # noqa: BLE001
                            logger.warning(
                                "Web UI daemon system audit auto-trigger failed: %s",
                                audit_exc,
                            )
            except RunSuspendedError:
                suspended = True
                logger.info("External UAT run for issue #%d suspended cleanly for restart.", issue_number)
            except Exception as exc:  # noqa: BLE001
                logger.exception("External UAT run failed: %s", exc)
                failed_run_id = ""
                prev_active: dict[str, Any] = {}
                with self._lock:
                    slot_info = self._active_worker_slots.get(slot_id) or {}
                    failed_run_id = str(slot_info.get("run_id") or "")
                    if failed_run_id and failed_run_id in self._active_runs:
                        prev_active = dict(self._active_runs.pop(failed_run_id))
                        self._run_metrics.pop(failed_run_id, None)
                    else:
                        for rid, run_obj in list(self._active_runs.items()):
                            if run_obj.get("issue_number") == issue_number:
                                failed_run_id = rid
                                prev_active = dict(self._active_runs.pop(rid))
                                self._run_metrics.pop(rid, None)
                                break
                    self._active_run = next(iter(self._active_runs.values()), None)
                    self._last_error = str(exc)
                self.broadcast(
                    {
                        "type": "run_error",
                        "run_id": failed_run_id or None,
                        "issue_number": issue_number,
                        "error": str(exc),
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                self.notifications.notify_run_error(
                    str(exc),
                    target_repo=self.config.target_repo,
                    issue_number=issue_number,
                    issue_title=str(prev_active.get("issue_title") or ""),
                    run_id=failed_run_id,
                )
            finally:
                with self._lock:
                    slot_info = self._active_worker_slots.pop(slot_id, {})
                    stale_rid = str(slot_info.get("run_id") or run_id_override or "")
                    if stale_rid and stale_rid in self._active_runs:
                        self._active_runs.pop(stale_rid, None)
                        self._run_metrics.pop(stale_rid, None)
                    self._active_run = next(iter(self._active_runs.values()), None)
                    self._worker_running = bool(self._active_worker_slots or self._active_runs)
                    self._invalidate_board_cache_unlocked()
                if not suspended and stale_rid:
                    self._pause_store.remove_paused_run(stale_rid)
                    self._pause_controller.clear_run_pause(stale_rid)
                if not suspended:
                    self._broadcast_worker_state()
                    self._broadcast_board_updated()
                    self._daemon_wake.set()

        thread = threading.Thread(
            target=_uat_worker,
            name=f"factory-ui-uat-worker-{issue_number}",
            daemon=True,
        )
        with self._lock:
            if slot_id in self._active_worker_slots:
                self._active_worker_slots[slot_id]["thread"] = thread
        self._worker_thread = thread
        thread.start()
        return {
            "started": True,
            "mode": "external_uat",
            "issue_number": issue_number,
            "provider": provider or self.config.external_uat.provider,
            "model": model or self.config.external_uat.model,
            "effort": effort or self.config.external_uat.effort,
        }

    def start_run_rescope(
        self,
        issue_number: int,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        skill: str | None = None,
        auto_apply: bool | None = None,
        from_daemon: bool = False,
        run_id_override: str | None = None,
        resume_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Launch an isolated Frontier rescope worker bound to a specific issue_number."""
        slot_id = f"rescope-slot-{uuid.uuid4().hex[:8]}"
        cancel_ev = threading.Event()
        max_parallel = self.config.parallel.effective_max_parallel

        with self._lock:
            if self._pause_controller.is_paused:
                raise RuntimeError(
                    "Factory is paused — resume the factory before starting new work."
                )
            daemon_running = bool(self._daemon_state.get("running"))
            if from_daemon and (not daemon_running or self._daemon_stop.is_set()):
                raise RuntimeError("Daemon is not running; refusing scheduled rescope dispatch.")
            for slot in self._active_worker_slots.values():
                if slot.get("issue_number") == issue_number:
                    raise RuntimeError(
                        f"Factory worker is already running issue #{issue_number}"
                    )
            for run_obj in self._active_runs.values():
                if run_obj.get("issue_number") == issue_number:
                    raise RuntimeError(
                        f"Factory worker is already running issue #{issue_number}"
                    )
            active_slot_count = self._occupied_parallel_slots_unlocked()
            if active_slot_count >= max_parallel:
                if max_parallel == 1 and self._active_run is not None:
                    msg = f"Factory worker is already running issue #{self._active_run['issue_number']}"
                else:
                    msg = (
                        f"Factory worker pool is at capacity "
                        f"({active_slot_count}/{max_parallel} active runs)"
                    )
                raise RuntimeError(msg)
            self._active_worker_slots[slot_id] = {
                "slot_id": slot_id,
                "issue_number": issue_number,
                "run_id": run_id_override,
                "cancel_event": cancel_ev,
                "initial_stage": "rescope",
                "initial_tier": "frontier",
                "from_daemon": from_daemon,
            }
            self._worker_running = True
            self._last_error = None
            if daemon_running:
                self._ensure_stats_sampler_unlocked()

        if daemon_running:
            self._hw_controller.record_dispatch(is_local_llm=False)
        self._broadcast_worker_state()

        def _rescope_worker() -> None:
            suspended = False
            try:
                cfg = self.config.model_copy(deep=True)

                def _event_wrapper(ev: dict[str, Any]) -> None:
                    if ev.get("type") == "run_started" and ev.get("run_id"):
                        with self._lock:
                            slot = self._active_worker_slots.get(slot_id)
                            if slot is not None:
                                slot["run_id"] = str(ev["run_id"])
                    self.handle_pipeline_event(ev)

                with (
                    run_log_context(run_id=run_id_override, issue_number=issue_number),
                    run_execution_control(
                        run_id=run_id_override,
                        issue_number=issue_number,
                        pause_controller=self._pause_controller,
                        cancel_event=cancel_ev,
                        on_event=_event_wrapper,
                    ),
                ):
                    if self._custom_rescope_runner is not None:
                        summary = self._custom_rescope_runner(
                            issue_number,
                            provider,
                            model,
                            effort,
                            skill,
                            auto_apply,
                            _event_wrapper,
                        )
                    else:
                        if self._orchestrator_factory is not None:
                            orchestrator = self._orchestrator_factory(cfg, _event_wrapper)
                            if hasattr(orchestrator, "pause_controller"):
                                orchestrator.pause_controller = self._pause_controller
                            if hasattr(orchestrator, "pause_store"):
                                orchestrator.pause_store = self._pause_store
                        else:
                            orchestrator = FactoryOrchestrator(
                                config=cfg,
                                github=self.github,
                                audit=self.audit,
                                on_event=_event_wrapper,
                                auth=self.github_auth,
                                notifications=self.notifications,
                                coordinator=self._coordinator,
                                hw_controller=self._hw_controller,
                                in_flight_issues_provider=self.get_in_flight_issues,
                                pause_controller=self._pause_controller,
                                pause_store=self._pause_store,
                            )
                        summary = orchestrator.run_rescope(
                            issue_number,
                            provider=provider,
                            model=model,
                            effort=effort,
                            skill=skill,
                            auto_apply=auto_apply,
                            run_id=run_id_override,
                            cancel_event=cancel_ev,
                            resume_metadata=resume_metadata,
                        )
                if from_daemon and isinstance(summary, RunSummary):
                    with self._lock:
                        self._daemon_state["completed_runs"] += 1
            except RunSuspendedError:
                suspended = True
                logger.info("Rescope run for issue #%d suspended cleanly for restart.", issue_number)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Automated rescope run failed for issue #%d: %s", issue_number, exc)
                failed_run_id = ""
                prev_active: dict[str, Any] = {}
                with self._lock:
                    slot_info = self._active_worker_slots.get(slot_id) or {}
                    failed_run_id = str(slot_info.get("run_id") or "")
                    if failed_run_id and failed_run_id in self._active_runs:
                        prev_active = dict(self._active_runs.pop(failed_run_id))
                        self._run_metrics.pop(failed_run_id, None)
                    else:
                        for rid, run_obj in list(self._active_runs.items()):
                            if run_obj.get("issue_number") == issue_number:
                                failed_run_id = rid
                                prev_active = dict(self._active_runs.pop(rid))
                                self._run_metrics.pop(rid, None)
                                break
                    self._active_run = next(iter(self._active_runs.values()), None)
                    self._last_error = str(exc)
                self.broadcast(
                    {
                        "type": "run_error",
                        "run_id": failed_run_id or None,
                        "issue_number": issue_number,
                        "error": str(exc),
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                self.notifications.notify_run_error(
                    str(exc),
                    target_repo=self.config.target_repo,
                    issue_number=issue_number,
                    issue_title=str(prev_active.get("issue_title") or ""),
                    run_id=failed_run_id,
                )
            finally:
                with self._lock:
                    slot_info = self._active_worker_slots.pop(slot_id, {})
                    stale_rid = str(slot_info.get("run_id") or run_id_override or "")
                    if stale_rid and stale_rid in self._active_runs:
                        self._active_runs.pop(stale_rid, None)
                        self._run_metrics.pop(stale_rid, None)
                    self._active_run = next(iter(self._active_runs.values()), None)
                    self._worker_running = bool(self._active_worker_slots or self._active_runs)
                    self._invalidate_board_cache_unlocked()
                if not suspended and stale_rid:
                    self._pause_store.remove_paused_run(stale_rid)
                    self._pause_controller.clear_run_pause(stale_rid)
                if not suspended:
                    self._broadcast_worker_state()
                    self._broadcast_board_updated()
                    self._daemon_wake.set()

        thread = threading.Thread(
            target=_rescope_worker,
            name=f"factory-ui-rescope-worker-{issue_number}",
            daemon=True,
        )
        with self._lock:
            if slot_id in self._active_worker_slots:
                self._active_worker_slots[slot_id]["thread"] = thread
        self._worker_thread = thread
        thread.start()
        return {
            "started": True,
            "mode": "rescope",
            "issue_number": issue_number,
            "provider": provider or self.config.rescope.provider,
            "model": model or self.config.rescope.model,
            "effort": effort or self.config.rescope.effort,
        }

    def start_run_resolve_block(
        self,
        issue_number: int,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        force: bool = True,
        from_daemon: bool = False,
        run_id_override: str | None = None,
        resume_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Launch a Frontier block-resolver worker for a blocked or needs-human issue."""
        if self._pause_controller.is_paused:
            raise RuntimeError("Factory is paused — resume the factory before starting new work.")
        if not self.config.block_resolver.enabled:
            raise ValueError("Block resolver is disabled in configuration.")

        # Validate issue exists & is open synchronously before spawning background slot
        issue = self.github.get_issue(issue_number)
        if issue.is_pull_request:
            raise ValueError(f"#{issue_number} is a pull request, not an issue.")
        if issue.state != "open":
            raise ValueError(f"Issue #{issue_number} is {issue.state} and cannot be resolved.")

        slot_id = f"resolve-slot-{uuid.uuid4().hex[:8]}"
        cancel_ev = threading.Event()
        max_parallel = self.config.parallel.effective_max_parallel

        with self._lock:
            if self._pause_controller.is_paused:
                raise RuntimeError(
                    "Factory is paused — resume the factory before starting new work."
                )
            daemon_running = bool(self._daemon_state.get("running"))
            if from_daemon and (not daemon_running or self._daemon_stop.is_set()):
                raise RuntimeError("Daemon is not running; refusing scheduled block resolver dispatch.")
            for slot in self._active_worker_slots.values():
                if slot.get("issue_number") == issue_number:
                    raise RuntimeError(
                        f"Factory worker is already running issue #{issue_number}"
                    )
            for run_obj in self._active_runs.values():
                if run_obj.get("issue_number") == issue_number:
                    raise RuntimeError(
                        f"Factory worker is already running issue #{issue_number}"
                    )
            active_slot_count = self._occupied_parallel_slots_unlocked()
            if active_slot_count >= max_parallel:
                if max_parallel == 1 and self._active_run is not None:
                    msg = f"Factory worker is already running issue #{self._active_run['issue_number']}"
                else:
                    msg = (
                        f"Factory worker pool is at capacity "
                        f"({active_slot_count}/{max_parallel} active runs)"
                    )
                raise RuntimeError(msg)
            self._active_worker_slots[slot_id] = {
                "slot_id": slot_id,
                "issue_number": issue_number,
                "run_id": run_id_override,
                "cancel_event": cancel_ev,
                "initial_stage": "block_resolver",
                "initial_tier": "frontier",
                "from_daemon": from_daemon,
            }
            self._worker_running = True
            self._last_error = None
            if daemon_running:
                self._ensure_stats_sampler_unlocked()

        if daemon_running:
            self._hw_controller.record_dispatch(is_local_llm=False)
        self._broadcast_worker_state()

        def _resolve_worker() -> None:
            suspended = False
            try:
                cfg = self.config.model_copy(deep=True)

                def _event_wrapper(ev: dict[str, Any]) -> None:
                    if ev.get("type") == "run_started" and ev.get("run_id"):
                        with self._lock:
                            slot = self._active_worker_slots.get(slot_id)
                            if slot is not None:
                                slot["run_id"] = str(ev["run_id"])
                    self.handle_pipeline_event(ev)

                with (
                    run_log_context(run_id=run_id_override, issue_number=issue_number),
                    run_execution_control(
                        run_id=run_id_override,
                        issue_number=issue_number,
                        pause_controller=self._pause_controller,
                        cancel_event=cancel_ev,
                        on_event=_event_wrapper,
                    ),
                ):
                    if self._custom_block_resolver_runner is not None:
                        summary = self._custom_block_resolver_runner(
                            issue_number,
                            provider,
                            model,
                            effort,
                            force,
                            _event_wrapper,
                        )
                    else:
                        if self._orchestrator_factory is not None:
                            orchestrator = self._orchestrator_factory(cfg, _event_wrapper)
                            if hasattr(orchestrator, "pause_controller"):
                                orchestrator.pause_controller = self._pause_controller
                            if hasattr(orchestrator, "pause_store"):
                                orchestrator.pause_store = self._pause_store
                        else:
                            orchestrator = FactoryOrchestrator(
                                config=cfg,
                                github=self.github,
                                audit=self.audit,
                                on_event=_event_wrapper,
                                auth=self.github_auth,
                                notifications=self.notifications,
                                coordinator=self._coordinator,
                                hw_controller=self._hw_controller,
                                in_flight_issues_provider=self.get_in_flight_issues,
                                pause_controller=self._pause_controller,
                                pause_store=self._pause_store,
                            )
                        summary = orchestrator.run_block_resolver(
                            issue_number,
                            provider=provider,
                            model=model,
                            effort=effort,
                            force=force,
                            run_id=run_id_override,
                            cancel_event=cancel_ev,
                            resume_metadata=resume_metadata,
                        )
                if from_daemon and isinstance(summary, RunSummary):
                    with self._lock:
                        self._daemon_state["completed_runs"] += 1
            except RunSuspendedError:
                suspended = True
                logger.info(
                    "Block resolver run for issue #%d suspended cleanly for restart.",
                    issue_number,
                )
            except Exception as exc:  # noqa: BLE001
                exc_msg = str(exc)
                if (
                    from_daemon
                    and isinstance(exc, ValueError)
                    and (
                        "already reached max_attempts_per_issue" in exc_msg
                        or "Daily block resolver cap reached" in exc_msg
                        or "neither status:blocked nor status:needs-human" in exc_msg
                        or "rescoped parent tracking issue" in exc_msg
                    )
                ):
                    logger.info(
                        "Skipping scheduled block resolver dispatch for issue #%d: %s",
                        issue_number,
                        exc_msg,
                    )
                    return
                logger.exception("Frontier block resolver run failed: %s", exc)
                failed_run_id = ""
                prev_active: dict[str, Any] = {}
                with self._lock:
                    slot_info = self._active_worker_slots.get(slot_id) or {}
                    failed_run_id = str(slot_info.get("run_id") or "")
                    if failed_run_id and failed_run_id in self._active_runs:
                        prev_active = dict(self._active_runs.pop(failed_run_id))
                        self._run_metrics.pop(failed_run_id, None)
                    else:
                        for rid, run_obj in list(self._active_runs.items()):
                            if run_obj.get("issue_number") == issue_number:
                                failed_run_id = rid
                                prev_active = dict(self._active_runs.pop(rid))
                                self._run_metrics.pop(rid, None)
                                break
                    self._active_run = next(iter(self._active_runs.values()), None)
                    self._last_error = str(exc)
                self.broadcast(
                    {
                        "type": "run_error",
                        "run_id": failed_run_id or None,
                        "issue_number": issue_number,
                        "error": str(exc),
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                self.notifications.notify_run_error(
                    str(exc),
                    target_repo=self.config.target_repo,
                    issue_number=issue_number,
                    issue_title=str(prev_active.get("issue_title") or ""),
                    run_id=failed_run_id,
                )
            finally:
                with self._lock:
                    slot_info = self._active_worker_slots.pop(slot_id, {})
                    stale_rid = str(slot_info.get("run_id") or run_id_override or "")
                    if stale_rid and stale_rid in self._active_runs:
                        self._active_runs.pop(stale_rid, None)
                        self._run_metrics.pop(stale_rid, None)
                    self._active_run = next(iter(self._active_runs.values()), None)
                    self._worker_running = bool(self._active_worker_slots or self._active_runs)
                    self._invalidate_board_cache_unlocked()
                if not suspended and stale_rid:
                    self._pause_store.remove_paused_run(stale_rid)
                    self._pause_controller.clear_run_pause(stale_rid)
                if not suspended:
                    self._broadcast_worker_state()
                    self._broadcast_board_updated()
                    self._daemon_wake.set()

        thread = threading.Thread(
            target=_resolve_worker,
            name=f"factory-ui-resolve-worker-{issue_number}",
            daemon=True,
        )
        with self._lock:
            if slot_id in self._active_worker_slots:
                self._active_worker_slots[slot_id]["thread"] = thread
        self._worker_thread = thread
        thread.start()
        return {
            "started": True,
            "mode": "block_resolver",
            "issue_number": issue_number,
            "provider": provider or self.config.block_resolver.provider,
            "model": model or self.config.block_resolver.model,
            "effort": effort or self.config.block_resolver.effort,
        }

    def start_daemon(
        self,
        interval_seconds: int | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        if self._pause_controller.is_paused:
            raise RuntimeError("Factory is paused — resume the factory before starting the daemon.")
        cfg = self._build_run_config(profile)
        interval = max(
            2, interval_seconds if interval_seconds is not None else cfg.poll_interval_seconds
        )
        with self._lock:
            if self._pause_controller.is_paused:
                raise RuntimeError(
                    "Factory is paused — resume the factory before starting the daemon."
                )
            if self._daemon_state["running"]:
                return dict(self._daemon_state)
            self._daemon_stop.clear()
            self._daemon_wake.clear()
            self._daemon_state = {
                "running": True,
                "paused": False,
                "interval_seconds": interval,
                "profile": cfg.active_profile,
                "polls": 0,
                "completed_runs": 0,
                "started_at": datetime.now(UTC).isoformat(),
                "next_poll_at": None,
            }
            self._ensure_stats_sampler_unlocked()
            snapshot = dict(self._daemon_state)

        eff_parallel = cfg.parallel.effective_max_parallel
        self.push_log(
            level="info",
            logger_name="vibefab.daemon",
            message=(
                f"Daemon started (profile={cfg.active_profile}, interval={interval}s, "
                f"max_parallel={eff_parallel}, local_llm_slots={min(cfg.parallel.max_local_llm_workers, eff_parallel)})."
            ),
        )
        self.broadcast(
            {
                "type": "daemon_state",
                "daemon": snapshot,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )

        def _daemon_loop() -> None:
            while not self._daemon_stop.is_set():
                self._daemon_wake.clear()
                if self._pause_controller.is_paused:
                    with self._lock:
                        was_paused_flag = bool(self._daemon_state.get("paused"))
                        self._daemon_state["paused"] = True
                        self._daemon_state["next_poll_at"] = None
                        ds_paused = dict(self._daemon_state) if not was_paused_flag else None
                    if ds_paused is not None:
                        self.broadcast(
                            {
                                "type": "daemon_state",
                                "daemon": ds_paused,
                                "timestamp": datetime.now(UTC).isoformat(),
                            }
                        )
                    self._daemon_wake.wait(1.0)
                    continue
                dispatched = 0
                decision_bottleneck: str | None = None
                with self._lock:
                    self._daemon_state["paused"] = False
                    self._daemon_state["polls"] += 1
                    self._daemon_state["next_poll_at"] = None
                    poll_profile = str(
                        self._daemon_state.get("profile") or self.config.active_profile
                    )
                    worker_snaps = self._active_worker_snapshots_unlocked()

                try:
                    self._hw_controller.update_config(self.config.parallel)
                    decision = self._hw_controller.evaluate(worker_snaps)
                    decision_bottleneck = decision.bottleneck
                    self.broadcast(
                        {
                            "type": "scheduler_status",
                            "scheduler_status": decision.model_dump(),
                            "active_run_ids": self.get_active_run_ids(),
                            "timestamp": datetime.now(UTC).isoformat(),
                        }
                    )

                    if (
                        not self._pause_controller.is_paused
                        and decision.available_slots > 0
                        and (decision.admit_local or decision.admit_non_gpu)
                    ):
                        if self._custom_runner is not None and self._github_instance is None:
                            # Test/demo custom runner without a backing GitHub queue
                            self._launch_single_run(
                                issue_number=None,
                                force_rework=False,
                                profile=poll_profile,
                                from_daemon=True,
                            )
                            dispatched += 1
                        else:
                            issues = self.github.list_issues(state="all")
                            open_prs = self.github.list_open_prs()
                            include_merge = bool(
                                self.config.external_uat.enabled
                                and self.config.external_uat.run_in_daemon
                            )
                            include_rescope = bool(
                                self.config.rescope.enabled
                                and self.config.rescope.run_in_daemon
                            )
                            include_block_resolver = bool(
                                self.config.block_resolver.enabled
                                and self.config.block_resolver.run_in_daemon
                            )
                            eligible_resolve: list[int] | None = None
                            if include_block_resolver:
                                from vibefab.block_resolver import (
                                    select_eligible_block_resolver_issues,
                                )

                                eligible_resolve = select_eligible_block_resolver_issues(
                                    issues=issues,
                                    open_prs=open_prs,
                                    github=self.github,
                                    audit=self.audit,
                                    config=self.config,
                                )
                            in_flight_nums = self.get_in_flight_issues()
                            raw_candidates = select_next_work_items(
                                issues,
                                open_prs=open_prs,
                                in_flight_issues=in_flight_nums,
                                max_items=max(len(issues), decision.available_slots),
                                include_merge=include_merge,
                                include_rescope=include_rescope,
                                include_block_resolver=include_block_resolver,
                                eligible_resolve_block_issues=eligible_resolve,
                                allow_local_llm=(
                                    decision.admit_local and decision.available_local_slots > 0
                                ),
                                allow_non_gpu=decision.admit_non_gpu,
                                max_local_llm_items=None,
                                story_affinity=self.config.parallel.story_affinity_enabled,
                            )
                            issues_by_num = {
                                iss.number: iss for iss in issues if not iss.is_pull_request
                            }
                            planned_by_issue: dict[int, list[str]] = {}
                            with self._lock:
                                for run_obj in self._active_runs.values():
                                    r_issue = run_obj.get("issue_number")
                                    r_planned = run_obj.get("planned_files")
                                    if isinstance(r_issue, int) and isinstance(r_planned, list):
                                        planned_by_issue.setdefault(r_issue, []).extend(
                                            str(p) for p in r_planned if isinstance(p, str)
                                        )
                            active_scopes: list[ActiveRunScope] = []
                            for active_num in sorted(in_flight_nums):
                                extra_files = planned_by_issue.get(active_num, [])
                                board_issue = issues_by_num.get(active_num)
                                if board_issue is not None:
                                    active_scopes.append(
                                        build_issue_scope(
                                            board_issue,
                                            all_issues=issues,
                                            extra_files=extra_files,
                                        )
                                    )
                                else:
                                    active_scopes.append(
                                        merge_active_run_scopes(
                                            ActiveRunScope(issue_number=active_num),
                                            extra_files=extra_files,
                                        )
                                    )
                            candidates = select_non_conflicting_candidates(
                                raw_candidates,
                                active_scopes,
                                max_slots=decision.available_slots,
                                enforce_parent_child_exclusion=(
                                    self.config.parallel.enforce_parent_child_exclusion
                                ),
                                avoid_file_overlap=self.config.parallel.avoid_file_overlap,
                                overlap_strict_mode=self.config.parallel.overlap_strict_mode,
                                all_issues=issues,
                                max_local_llm_slots=(
                                    decision.available_local_slots if decision.admit_local else 0
                                ),
                            )
                            for cand in candidates:
                                if self._daemon_stop.is_set() or self._pause_controller.is_paused:
                                    break
                                try:
                                    if cand.kind == "merge":
                                        self.start_run_uat(
                                            cand.issue_number,
                                            from_daemon=True,
                                        )
                                        dispatched += 1
                                    elif cand.kind in {"rework", "ready"}:
                                        self._launch_single_run(
                                            issue_number=cand.issue_number,
                                            force_rework=(cand.kind == "rework"),
                                            profile=poll_profile,
                                            from_daemon=True,
                                        )
                                        dispatched += 1
                                    elif cand.kind == "rescope":
                                        self.start_run_rescope(
                                            cand.issue_number,
                                            from_daemon=True,
                                        )
                                        dispatched += 1
                                    elif cand.kind == "resolve_block":
                                        self.start_run_resolve_block(
                                            cand.issue_number,
                                            force=False,
                                            from_daemon=True,
                                        )
                                        dispatched += 1
                                except RuntimeError:
                                    break
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Daemon poll error: %s", exc)

                if self._daemon_stop.is_set():
                    break

                with self._lock:
                    has_active = bool(self._active_worker_slots or self._active_runs)
                if dispatched > 0 or has_active or decision_bottleneck == "cooldown":
                    wait_secs = min(float(interval), 3.0)
                else:
                    wait_secs = float(interval)

                next_at = (datetime.now(UTC) + timedelta(seconds=wait_secs)).isoformat()
                with self._lock:
                    self._daemon_state["next_poll_at"] = (
                        None if self._pause_controller.is_paused else next_at
                    )
                    ds = dict(self._daemon_state)
                self.broadcast(
                    {
                        "type": "daemon_state",
                        "daemon": ds,
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                self._daemon_wake.wait(wait_secs)
                if self._daemon_stop.is_set():
                    break

            with self._lock:
                self._daemon_state["running"] = False
                self._daemon_state["paused"] = False
                self._daemon_state["next_poll_at"] = None
                ds = dict(self._daemon_state)
                if not self._subscribers:
                    self._stats_stop.set()
            self.push_log(
                level="info",
                logger_name="vibefab.daemon",
                message="Daemon stopped.",
            )
            self.broadcast(
                {
                    "type": "daemon_state",
                    "daemon": ds,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )

        thread = threading.Thread(target=_daemon_loop, name="factory-ui-daemon", daemon=True)
        self._daemon_thread = thread
        thread.start()
        return snapshot

    def stop_daemon(self) -> dict[str, Any]:
        self._daemon_stop.set()
        self._daemon_wake.set()
        with self._lock:
            self._daemon_state["running"] = False
            self._daemon_state["paused"] = False
            self._daemon_state["next_poll_at"] = None
            snapshot = dict(self._daemon_state)
            if not self._subscribers:
                self._stats_stop.set()
        self.broadcast(
            {
                "type": "daemon_state",
                "daemon": snapshot,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return snapshot

    # ------------------------------------------------------------------
    # GitHub App Authentication, Manifest Setup & Webhook Receiver
    # ------------------------------------------------------------------

    def get_github_auth_status(self, *, verify: bool = False) -> dict[str, Any]:
        if self.demo_mode:
            return {
                "mode": "demo",
                "configured_mode": self.config.github.auth_mode,
                "app_configured": True,
                "stored_in_state": False,
                "token_available": True,
                "app_id": "demo-app",
                "app_slug": "vibefab-demo",
                "app_name": "VibeFab (Demo)",
                "app_owner": "acme",
                "app_html_url": None,
                "install_url": None,
                "installation_id": 1,
                "installation_ok": True,
                "installations_count": 1,
                "permissions": {
                    "contents": "write",
                    "issues": "write",
                    "pull_requests": "write",
                    "metadata": "read",
                },
                "source": "demo",
                "bot_name": "vibefab-demo[bot]",
                "bot_email": "vibefab-demo[bot]@users.noreply.github.com",
                "webhook_configured": False,
                "webhook_auto_run": False,
                "webhook_endpoint": "/api/webhooks/github",
                "target_repo": self.config.target_repo,
                "error": None,
            }

        webhook_configured = bool(
            resolve_webhook_secret(self.config.github, self.config.state_dir)
        )
        webhook_auto_run = resolve_webhook_auto_run(self.config.github, self.config.state_dir)
        stored_in_state = self._app_store.exists()

        try:
            auth = self.github_auth
            assert auth is not None
            summary = auth.status_summary(repo=self.config.target_repo, verify=verify)
        except Exception as exc:  # noqa: BLE001
            summary = {
                "mode": "unconfigured",
                "app_configured": False,
                "token_available": False,
                "app_id": str(self.config.github.app_id) if self.config.github.app_id else None,
                "app_slug": self.config.github.app_slug,
                "app_name": None,
                "app_owner": None,
                "app_html_url": None,
                "install_url": None,
                "installation_id": self.config.github.installation_id,
                "installation_ok": False,
                "installations_count": None,
                "permissions": {},
                "source": "none",
                "bot_name": "VibeFab",
                "bot_email": "vibefab@local",
                "target_repo": self.config.target_repo,
                "error": str(exc),
            }

        return {
            **summary,
            "configured_mode": self.config.github.auth_mode,
            "stored_in_state": stored_in_state,
            "webhook_configured": webhook_configured,
            "webhook_auto_run": webhook_auto_run,
            "webhook_endpoint": "/api/webhooks/github",
        }

    def reload_github_auth(self, *, verify: bool = False) -> dict[str, Any]:
        with self._lock:
            old_client = self._github_instance
            if isinstance(old_client, RestGitHubClient):
                with contextlib.suppress(Exception):
                    old_client.close()
            self._github_instance = None
            if not self._injected_auth:
                self._auth_provider = None
            elif self._auth_provider is not None:
                self._auth_provider.invalidate_caches()
            self._invalidate_board_cache_unlocked(clear_stale=True)

        status = self.get_github_auth_status(verify=verify)
        self.broadcast(
            {
                "type": "github_auth_updated",
                "github_auth": status,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        self._broadcast_board_updated(immediate=True)
        return status

    def start_github_app_manifest(
        self,
        *,
        base_url: str,
        app_name: str = "VibeFab",
        org: str | None = None,
        webhook_url: str | None = None,
        webhook_auto_run: bool = False,
    ) -> dict[str, Any]:
        if self.demo_mode:
            raise RuntimeError("GitHub App creation is disabled in --demo mode.")

        state = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            # Prune stale manifest states (> 30 min)
            self._manifest_states = {
                k: v for k, v in self._manifest_states.items() if now - v["created_at"] < 1800
            }
            self._manifest_states[state] = {
                "created_at": now,
                "webhook_auto_run": bool(webhook_auto_run),
            }

        redirect_url = f"{base_url.rstrip('/')}/api/github/app/callback"
        manifest = build_github_app_manifest(
            redirect_url=redirect_url,
            app_name=app_name,
            webhook_url=webhook_url,
        )
        action_url = manifest_creation_url(
            web_base=self.config.github.web_base,
            org=org,
            state=state,
        )
        return {
            "action_url": action_url,
            "manifest": manifest,
            "manifest_json": json.dumps(manifest),
            "state": state,
            "redirect_url": redirect_url,
        }

    def complete_github_app_manifest(
        self,
        *,
        code: str,
        state: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> dict[str, Any]:
        if self.demo_mode:
            raise RuntimeError("GitHub App callback is disabled in --demo mode.")

        webhook_auto_run = False
        with self._lock:
            if not state or state not in self._manifest_states:
                raise ValueError("Invalid or expired GitHub App setup state token.")
            meta = self._manifest_states.pop(state)
            webhook_auto_run = bool(meta.get("webhook_auto_run", False))

        conversion = exchange_manifest_code(
            code,
            api_base=self.config.github.api_base,
            http_client=http_client,
        )
        saved = self._app_store.save_from_manifest_conversion(
            conversion,
            webhook_auto_run=webhook_auto_run,
        )
        status = self.reload_github_auth(verify=False)
        self.push_log(
            level="info",
            logger_name="vibefab.github_app",
            message=(
                f"Connected GitHub App '{saved.get('app_slug') or saved.get('app_id')}' "
                f"(App ID {saved.get('app_id')}) via Manifest flow."
            ),
        )
        return status

    def configure_github_app(
        self,
        *,
        app_id: str,
        private_key_path: str | None = None,
        private_key_pem: str | None = None,
        installation_id: int | None = None,
        app_slug: str | None = None,
        webhook_secret: str | None = None,
        webhook_auto_run: bool | None = None,
    ) -> dict[str, Any]:
        if self.demo_mode:
            raise RuntimeError("GitHub App configuration is disabled in --demo mode.")
        cleaned_id = str(app_id).strip()
        if not cleaned_id:
            raise ValueError("app_id is required.")

        saved = self._app_store.save(
            app_id=cleaned_id,
            private_key_pem=private_key_pem,
            private_key_path=private_key_path,
            installation_id=installation_id,
            app_slug=(app_slug or "").strip() or None,
            webhook_secret=(webhook_secret or "").strip() if webhook_secret is not None else None,
            webhook_auto_run=webhook_auto_run,
        )
        status = self.reload_github_auth(verify=False)
        self.push_log(
            level="info",
            logger_name="vibefab.github_app",
            message=f"Saved GitHub App configuration (App ID {saved['app_id']}).",
        )
        return status

    def disconnect_github_app(self) -> dict[str, Any]:
        if self.demo_mode:
            raise RuntimeError("GitHub App disconnect is disabled in --demo mode.")
        self._app_store.clear()
        status = self.reload_github_auth(verify=False)
        self.push_log(
            level="info",
            logger_name="vibefab.github_app",
            message=f"Removed saved GitHub App credentials from {self.config.state_dir}.",
        )
        return status

    def handle_github_webhook(
        self,
        *,
        event_name: str,
        delivery_id: str,
        raw_body: bytes,
        signature: str | None,
    ) -> dict[str, Any]:
        secret = resolve_webhook_secret(self.config.github, self.config.state_dir)
        if not secret:
            raise RuntimeError(
                "GitHub webhook secret is not configured. Set GITHUB_WEBHOOK_SECRET, "
                "`github.webhook_secret`, or connect a GitHub App."
            )
        if not verify_github_webhook_signature(raw_body, signature, secret):
            raise PermissionError("Invalid X-Hub-Signature-256 webhook signature.")

        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid webhook JSON payload: {exc}") from exc

        if not isinstance(payload, dict):
            raise ValueError("Webhook payload must be a JSON object.")

        event = event_name.strip().lower()
        action = str(payload.get("action") or "")

        if event == "ping":
            zen = str(payload.get("zen") or "")
            self.push_log(
                level="info",
                logger_name="vibefab.webhook",
                message=f"Received GitHub webhook ping (delivery={delivery_id or 'unknown'}): {zen}",
            )
            return {"ok": True, "event": "ping", "delivery_id": delivery_id, "zen": zen}

        if event in {"installation", "installation_repositories"}:
            with self._lock:
                if self._auth_provider is not None:
                    self._auth_provider.invalidate_caches()
                self._invalidate_board_cache_unlocked()
            self.push_log(
                level="info",
                logger_name="vibefab.webhook",
                message=f"GitHub App {event} ({action}) received — refreshed repository access.",
            )
            self.broadcast(
                {
                    "type": "github_auth_updated",
                    "github_auth": self.get_github_auth_status(verify=False),
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            self.broadcast(
                {
                    "type": "repos_updated",
                    "repos": self.list_repos(),
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            return {
                "ok": True,
                "event": event,
                "action": action,
                "delivery_id": delivery_id,
                "handled": True,
            }

        repo_full_name = str((payload.get("repository") or {}).get("full_name") or "")
        if event not in {
            "issues",
            "issue_comment",
            "pull_request",
            "pull_request_review",
            "pull_request_review_comment",
        }:
            return {
                "ok": True,
                "event": event,
                "action": action,
                "delivery_id": delivery_id,
                "ignored": True,
                "reason": "unsupported_event",
            }

        if repo_full_name and repo_full_name.lower() != self.config.target_repo.lower():
            return {
                "ok": True,
                "event": event,
                "action": action,
                "repository": repo_full_name,
                "delivery_id": delivery_id,
                "ignored": True,
                "reason": "different_repo",
            }

        self.invalidate_board_cache()
        self.push_log(
            level="info",
            logger_name="vibefab.webhook",
            message=(
                f"Webhook `{event}`"
                + (f" ({action})" if action else "")
                + f" for {repo_full_name or self.config.target_repo} — refreshed board."
            ),
        )
        self._broadcast_board_updated(
            source="webhook",
            event=event,
            action=action,
        )

        with self._lock:
            daemon_running = bool(self._daemon_state["running"])
            worker_busy = self._worker_running

        factory_paused = self._pause_controller.is_paused
        daemon_woken = False
        if daemon_running and not factory_paused:
            self._daemon_wake.set()
            daemon_woken = True

        auto_run_started = False
        actionable_triggers = {
            ("issues", "labeled"),
            ("issues", "opened"),
            ("issues", "reopened"),
            ("pull_request", "closed"),
            ("pull_request_review", "submitted"),
            ("issue_comment", "created"),
            ("pull_request_review_comment", "created"),
        }
        if (
            not factory_paused
            and not daemon_running
            and not worker_busy
            and resolve_webhook_auto_run(self.config.github, self.config.state_dir)
            and (event, action) in actionable_triggers
        ):
            try:
                self.start_run_next()
                auto_run_started = True
            except RuntimeError:
                auto_run_started = False

        return {
            "ok": True,
            "event": event,
            "action": action,
            "repository": repo_full_name or self.config.target_repo,
            "delivery_id": delivery_id,
            "board_refreshed": True,
            "daemon_woken": daemon_woken,
            "auto_run_started": auto_run_started,
        }

    def demo_merge_pr(self, issue_number: int) -> dict[str, Any]:
        if not self.demo_mode or self._demo_merge_fn is None:
            raise RuntimeError("Simulated PR merge is only available in --demo mode.")
        result = self._demo_merge_fn(issue_number)
        self._resolve_system_audit_findings_for_done_issue(self.config.target_repo, issue_number)
        self.invalidate_board_cache()
        self.push_log(
            level="info",
            logger_name="vibefab.demo",
            message=f"Simulated out-of-band merge for issue #{issue_number} — closed issue and refreshed DAG.",
        )
        self._broadcast_board_updated(immediate=True)
        return result

    # ------------------------------------------------------------------
    # Refinement Studio (Frontier Prep Workflow)
    # ------------------------------------------------------------------

    def _ensure_synced_refinement_worktree(self, base_clone: Path, safe_slug: str) -> Path:
        """Maintain a clean detached read-only worktree synced to `origin/<default_branch>`."""
        base_clone = base_clone.resolve()
        refine_wt = (self.config.refinement_worktrees_dir / safe_slug).resolve()
        default_branch = self.config.default_branch or "main"

        with self._refinement_sync_lock:
            now = time.monotonic()
            last_fetch = self._refinement_fetch_timestamps.get(safe_slug, 0.0)
            needs_fetch = (not (refine_wt / ".git").exists()) or (now - last_fetch >= 30.0)

            if needs_fetch:
                fetch_cmd: list[str] = ["git", "-C", str(base_clone)]
                token: str | None = None
                try:
                    auth = self.github_auth
                    if auth is not None:
                        token = auth.get_token()
                except Exception:  # noqa: BLE001
                    token = None
                if token:
                    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
                    fetch_cmd.extend(
                        ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]
                    )
                fetch_cmd.extend(["fetch", "--quiet", "origin", default_branch])
                try:
                    subprocess.run(
                        fetch_cmd,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=20,
                    )
                    self._refinement_fetch_timestamps[safe_slug] = now
                except (OSError, subprocess.TimeoutExpired) as exc:
                    logger.debug("Refinement fetch skipped for %s: %s", safe_slug, exc)

            # Resolve target ref: prefer origin/<default_branch>, fall back to HEAD
            target_ref = f"origin/{default_branch}"
            verify = subprocess.run(
                ["git", "-C", str(base_clone), "rev-parse", "--verify", f"{target_ref}^{{commit}}"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            if verify.returncode != 0:
                target_ref = "HEAD"
                verify = subprocess.run(
                    ["git", "-C", str(base_clone), "rev-parse", "--verify", "HEAD^{commit}"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                if verify.returncode != 0:
                    return base_clone
            target_sha = verify.stdout.strip()

            try:
                refine_wt.parent.mkdir(parents=True, exist_ok=True)
                if not (refine_wt / ".git").exists():
                    add_proc = subprocess.run(
                        [
                            "git",
                            "-C",
                            str(base_clone),
                            "worktree",
                            "add",
                            "--detach",
                            "--force",
                            str(refine_wt),
                            target_sha,
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=30,
                    )
                    if add_proc.returncode != 0:
                        logger.warning(
                            "Could not create refinement worktree for %s: %s",
                            safe_slug,
                            (add_proc.stderr or add_proc.stdout).strip()[:300],
                        )
                        return base_clone
                else:
                    cur = subprocess.run(
                        ["git", "-C", str(refine_wt), "rev-parse", "HEAD"],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=5,
                    )
                    if cur.returncode != 0 or cur.stdout.strip() != target_sha:
                        subprocess.run(
                            [
                                "git",
                                "-C",
                                str(refine_wt),
                                "checkout",
                                "--detach",
                                "--force",
                                target_sha,
                            ],
                            capture_output=True,
                            text=True,
                            check=False,
                            timeout=20,
                        )
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.warning("Failed syncing refinement worktree for %s: %s", safe_slug, exc)
                return base_clone

        return refine_wt if refine_wt.is_dir() else base_clone

    def _resolve_local_repo_path(self, repo_full_name: str) -> Path | None:
        """Locate a local checkout of `repo_full_name` for read-only refinement inspection."""
        if self._repos_dir is not None and self._repos_dir.is_dir():
            try:
                for entry in scan_local_repos(self._repos_dir):
                    if str(entry.get("full_name") or "").lower() == repo_full_name.lower():
                        lp = entry.get("local_path")
                        if lp and Path(str(lp)).is_dir():
                            return Path(str(lp))
            except Exception:  # noqa: BLE001
                pass

        # Check VibeFab's managed workspace base clone and sync a clean detached refinement worktree
        owner_repo = repo_full_name.strip("/")
        safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", owner_repo)
        managed_clone = self.config.workspaces_dir / safe_slug / "repo"
        if (managed_clone / ".git").exists():
            return self._ensure_synced_refinement_worktree(managed_clone, safe_slug)

        # Also check sibling workspace folders
        for base in (Path.cwd(), Path.cwd().parent, Path.home()):
            for candidate in (base / owner_repo, base / owner_repo.split("/")[-1]):
                if (candidate / ".git").exists():
                    return candidate
        return None

    def _broadcast_refinement_session(
        self,
        session_dict: dict[str, Any],
        event_name: str = "refinement_session_updated",
    ) -> None:
        summary = self.refinement_store.session_to_summary(session_dict)
        self.broadcast(
            {
                "type": event_name,
                "session_id": summary.get("id"),
                "stage": summary.get("stage"),
                "active_stage_running": summary.get("active_stage_running"),
                "session": summary,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )

    def _refinement_event_cb(self, ev: dict[str, Any]) -> None:
        self.broadcast(ev)

    def _run_refinement_task(
        self,
        session_id: str,
        stage_name: str,
        fn: Callable[[], Any],
        *,
        async_run: bool = False,
    ) -> dict[str, Any]:
        if not async_run:
            existing = self.refinement_store.get_session(session_id)
            if existing is not None and self.refinement_engine.is_session_running(session_id):
                running = existing.active_stage_running or "another stage"
                raise RuntimeError(
                    f"Session '{session_id}' is already running '{running}'."
                )
            if existing is not None:
                running_preview = existing.model_copy(
                    update={"active_stage_running": stage_name, "last_error": None}
                )
                self._broadcast_refinement_session(running_preview.model_dump(mode="json"))
            try:
                session = fn()
            except Exception:
                latest = self.refinement_store.get_session(session_id)
                if latest is not None:
                    self._broadcast_refinement_session(latest.model_dump(mode="json"))
                raise
            payload: dict[str, Any] = session.model_dump(mode="json")
            self._broadcast_refinement_session(payload)
            return payload

        existing = self.refinement_store.get_session(session_id)
        if existing is None:
            raise KeyError(f"Refinement session '{session_id}' not found.")
        if existing.active_stage_running or self.refinement_engine.is_session_running(session_id):
            running = existing.active_stage_running or "another stage"
            raise RuntimeError(
                f"Session '{session_id}' is already running '{running}'."
            )
        existing.active_stage_running = stage_name
        existing.last_error = None
        self.refinement_store.save_session(existing)
        self._broadcast_refinement_session(existing.model_dump(mode="json"))

        def _bg() -> None:
            try:
                updated = fn()
                self._broadcast_refinement_session(updated.model_dump(mode="json"))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Refinement stage '%s' failed for %s: %s", stage_name, session_id, exc)
                latest = self.refinement_store.get_session(session_id)
                if latest is not None:
                    self._broadcast_refinement_session(latest.model_dump(mode="json"))

        threading.Thread(target=_bg, daemon=True, name=f"sf-refine-{stage_name}").start()
        return existing.model_dump(mode="json")

    def get_refinement_context(self) -> dict[str, Any]:
        return self.refinement_engine.inspect_repo_context(self.config.target_repo)

    def list_refinement_sessions(self, limit: int = 50, *, summary: bool = True) -> dict[str, Any]:
        if summary:
            return {
                "repo_full_name": self.config.target_repo,
                "sessions": self.refinement_store.list_session_summaries(
                    repo_full_name=self.config.target_repo,
                    limit=limit,
                ),
            }
        sessions = self.refinement_store.list_sessions(
            repo_full_name=self.config.target_repo,
            limit=limit,
        )
        return {
            "repo_full_name": self.config.target_repo,
            "sessions": [s.model_dump(mode="json") for s in sessions],
        }

    def get_refinement_session(self, session_id: str) -> dict[str, Any]:
        session = self.refinement_store.get_session(session_id)
        if session is None:
            raise KeyError(f"Refinement session '{session_id}' not found.")
        turns = self.refinement_store.list_turns(session_id)
        data = session.model_dump(mode="json")
        data["turns"] = [t.model_dump(mode="json") for t in turns]
        return data

    def create_refinement_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_grill = payload.get("grill_enabled")
        grill_enabled = None if raw_grill is None else bool(raw_grill)
        session = self.refinement_engine.create_session(
            title=str(payload.get("title") or ""),
            raw_input=str(payload.get("raw_input") or ""),
            mode=payload.get("mode") or "idea",
            refinement_depth=payload.get("refinement_depth"),
            source_issue_number=payload.get("source_issue_number"),
            adr_policy=payload.get("adr_policy") or "auto",
            sanitization_enabled=bool(payload.get("sanitization_enabled", False)),
            grill_enabled=grill_enabled,
            provider=payload.get("provider"),
            model=payload.get("model"),
            effort=payload.get("effort"),
            overlay_skill=payload.get("overlay_skill"),
            repo_full_name=self.config.target_repo,
        )
        out = session.model_dump(mode="json")
        self._broadcast_refinement_session(out)
        return out

    def update_refinement_session(self, session_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        saved = self.refinement_engine.update_session(session_id, patch)
        out = saved.model_dump(mode="json")
        self._broadcast_refinement_session(out)
        return out

    def delete_refinement_session(self, session_id: str) -> dict[str, Any]:
        deleted = self.refinement_store.delete_session(session_id)
        if not deleted:
            raise KeyError(f"Refinement session '{session_id}' not found.")
        try:
            for updated_report in self.audit.unlink_refinement_session_from_system_audits(
                session_id
            ):
                self._broadcast_system_audit_updated(updated_report)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not unlink deleted refinement session from system audits: %s", exc)
        return {"deleted": True, "session_id": session_id}

    def run_refinement_ground(
        self,
        session_id: str,
        *,
        grounding_mode: str | None = None,
        async_run: bool = False,
    ) -> dict[str, Any]:
        return self._run_refinement_task(
            session_id,
            "grounding",
            lambda: self.refinement_engine.run_grounding(
                session_id,
                grounding_mode=grounding_mode,  # type: ignore[arg-type]
                on_event=self._refinement_event_cb,
            ),
            async_run=async_run,
        )

    def run_refinement_fast_refine(
        self,
        session_id: str,
        *,
        async_run: bool = False,
        auto_publish: bool = False,
        queue_label: str | None = None,
        grounding_mode: str | None = None,
    ) -> dict[str, Any]:
        def _exec() -> Any:
            updated = self.refinement_engine.run_fast_refine(
                session_id,
                auto_publish=auto_publish,
                queue_label=queue_label,
                grounding_mode=grounding_mode,  # type: ignore[arg-type]
                on_event=self._refinement_event_cb,
            )
            if auto_publish and updated.stage == "published":
                self.invalidate_board_cache()
                self._broadcast_board_updated(source="refinement_fast_publish")
            return updated

        return self._run_refinement_task(
            session_id,
            "fast_refine",
            _exec,
            async_run=async_run,
        )

    def run_refinement_clarify(self, session_id: str, *, async_run: bool = False) -> dict[str, Any]:
        return self._run_refinement_task(
            session_id,
            "clarifying",
            lambda: self.refinement_engine.run_clarify(session_id, on_event=self._refinement_event_cb),
            async_run=async_run,
        )

    def answer_refinement_grill(
        self,
        session_id: str,
        *,
        selected_option_id: str | None = None,
        custom_answer: str = "",
        finish_early: bool = False,
        async_run: bool = False,
    ) -> dict[str, Any]:
        return self._run_refinement_task(
            session_id,
            "clarifying",
            lambda: self.refinement_engine.answer_grill_question(
                session_id,
                selected_option_id=selected_option_id,
                custom_answer=custom_answer,
                finish_early=finish_early,
                on_event=self._refinement_event_cb,
            ),
            async_run=async_run,
        )

    def submit_refinement_decisions(
        self,
        session_id: str,
        *,
        selections: dict[str, str],
        custom_answers: dict[str, str] | None = None,
        adr_mode_selected: str | None = None,
        adr_markdown: str | None = None,
    ) -> dict[str, Any]:
        session = self.refinement_engine.submit_decisions(
            session_id,
            selections=selections,
            custom_answers=custom_answers,
            adr_mode_selected=adr_mode_selected,
            adr_markdown=adr_markdown,
        )
        out = session.model_dump(mode="json")
        self._broadcast_refinement_session(out)
        return out

    def run_refinement_slice(self, session_id: str, *, async_run: bool = False) -> dict[str, Any]:
        return self._run_refinement_task(
            session_id,
            "slicing",
            lambda: self.refinement_engine.run_slice(session_id, on_event=self._refinement_event_cb),
            async_run=async_run,
        )

    def refine_session_story(
        self,
        session_id: str,
        story_key: str,
        *,
        action: str,
        instruction: str = "",
        async_run: bool = False,
    ) -> dict[str, Any]:
        return self._run_refinement_task(
            session_id,
            f"refine:{story_key}",
            lambda: self.refinement_engine.refine_story(
                session_id,
                story_key,
                action=action,
                instruction=instruction,
                on_event=self._refinement_event_cb,
            ),
            async_run=async_run,
        )

    def run_refinement_dor_audit(self, session_id: str, *, async_run: bool = False) -> dict[str, Any]:
        return self._run_refinement_task(
            session_id,
            "dor_audit",
            lambda: self.refinement_engine.run_dor_audit(session_id, on_event=self._refinement_event_cb),
            async_run=async_run,
        )

    def run_refinement_auto_fix(self, session_id: str, *, async_run: bool = False) -> dict[str, Any]:
        return self._run_refinement_task(
            session_id,
            "auto_fix_dor",
            lambda: self.refinement_engine.run_auto_fix_dor(
                session_id, on_event=self._refinement_event_cb
            ),
            async_run=async_run,
        )

    def publish_refinement_session(
        self,
        session_id: str,
        *,
        queue_label: str | None = None,
        adr_mode: str | None = None,
        dry_run: bool = False,
        allow_dor_override: bool = False,
    ) -> dict[str, Any]:
        if not dry_run:
            existing = self.refinement_store.get_session(session_id)
            if existing is not None and self.refinement_engine.is_session_running(session_id):
                running = existing.active_stage_running or "another stage"
                raise RuntimeError(
                    f"Session '{session_id}' is already running '{running}'."
                )
            if existing is not None:
                running_preview = existing.model_copy(
                    update={"active_stage_running": "publishing", "last_error": None}
                )
                self._broadcast_refinement_session(running_preview.model_dump(mode="json"))
        try:
            session, result = self.refinement_engine.publish_session(
                session_id,
                queue_label=queue_label,
                adr_mode=adr_mode,
                dry_run=dry_run,
                allow_dor_override=allow_dor_override,
            )
        except Exception:
            if not dry_run:
                latest = self.refinement_store.get_session(session_id)
                if latest is not None:
                    self._broadcast_refinement_session(latest.model_dump(mode="json"))
            raise
        if not dry_run:
            self.invalidate_board_cache()
            self._broadcast_board_updated(source="refinement_publish")
            self._broadcast_refinement_session(session.model_dump(mode="json"))
        return {
            "session": session.model_dump(mode="json"),
            "publish_result": result.model_dump(mode="json"),
        }

    def cancel_refinement_session(self, session_id: str) -> dict[str, Any]:
        canceled = self.refinement_engine.cancel_session(session_id)
        return {"canceled": canceled, "session_id": session_id}

    def list_refinement_lessons(self) -> dict[str, Any]:
        lessons = self.refinement_store.list_lessons(repo_full_name=self.config.target_repo)
        if not lessons and self.demo_mode:
            lessons = self.refinement_engine.harvest_lessons(self.audit, repo_full_name=self.config.target_repo)
        return {
            "repo_full_name": self.config.target_repo,
            "lessons": [les.model_dump(mode="json") for les in lessons],
        }

    def harvest_refinement_lessons(self) -> dict[str, Any]:
        lessons = self.refinement_engine.harvest_lessons(
            self.audit,
            repo_full_name=self.config.target_repo,
        )
        return {
            "repo_full_name": self.config.target_repo,
            "lessons": [les.model_dump(mode="json") for les in lessons],
        }

    def promote_refinement_lesson(self, lesson_id: str, *, open_pr: bool = True) -> dict[str, Any]:
        updated = self.refinement_engine.promote_lesson(lesson_id, open_pr=open_pr)
        return {"lesson": updated.model_dump(mode="json")}

    def dismiss_refinement_lesson(self, lesson_id: str) -> dict[str, Any]:
        updated = self.refinement_engine.dismiss_lesson(lesson_id)
        return {"lesson": updated.model_dump(mode="json")}

    def scaffold_refinement_overlay(self, *, open_pr: bool = False) -> dict[str, Any]:
        return self.refinement_engine.scaffold_repo_overlay(
            repo_full_name=self.config.target_repo,
            open_pr=open_pr,
        )

    # ------------------------------------------------------------------
    # Phase Skill Interface Readiness & Interactive Onboarding Wizard
    # ------------------------------------------------------------------

    def _demo_skills_report(self) -> dict[str, Any]:
        from vibefab.skills import (
            ORDERED_PHASE_KEYS,
            PHASE_SKILL_CONTRACTS,
            SKILL_CONTRACT_VERSION,
            PhaseSkillStatus,
            RepoSkillValidationReport,
        )

        demo_onboarded = getattr(self, "_demo_skills_onboarded", False)
        phases: list[PhaseSkillStatus] = []
        missing_req: list[str] = []
        for key in ORDERED_PHASE_KEYS:
            c = PHASE_SKILL_CONTRACTS[key]
            required = c.requirement == "core" or key in {"security_review", "ux_ui_review"}
            if demo_onboarded or key in {"spec", "plan", "test", "code_review"}:
                status_val = "ok"
                char_count = min(1400, c.max_chars // 2)
                skill_path: str | None = c.default_rel_path
                skill_name: str | None = c.canonical_skill_name
            elif required:
                status_val = "missing"
                char_count = 0
                skill_path = None
                skill_name = None
                missing_req.append(key)
            else:
                status_val = "optional_missing"
                char_count = 0
                skill_path = None
                skill_name = None
            phases.append(
                PhaseSkillStatus(
                    phase=key,
                    canonical_skill_name=c.canonical_skill_name,
                    expected_path=c.default_rel_path,
                    requirement=c.requirement,
                    required=required,
                    status=status_val,  # type: ignore[arg-type]
                    reason="Demo repository" if required else "Optional / disabled in demo",
                    skill_name=skill_name,
                    skill_path=skill_path,
                    source="convention" if status_val == "ok" else None,
                    contract_version=SKILL_CONTRACT_VERSION if status_val == "ok" else None,
                    char_count=char_count,
                    max_chars=c.max_chars,
                )
            )
        report = RepoSkillValidationReport(
            ready=not missing_req,
            contract_version=SKILL_CONTRACT_VERSION,
            repo_path=f"demo://{self.config.target_repo}",
            detected_stack="python",
            has_agents_md=demo_onboarded,
            agents_md_path="AGENTS.md" if demo_onboarded else None,
            is_greenfield=False,
            has_ui_surfaces=True,
            has_security_surfaces=True,
            merge_enabled=False,
            phases=phases,
            missing_required=missing_req,
        )
        return report.model_dump(mode="json", exclude={"resolved_skills"})

    def _resolved_onboarding_defaults(self) -> tuple[str, str, str]:
        from vibefab.skills import resolve_onboarding_model_effort

        return resolve_onboarding_model_effort(factory_config=self.config)

    def get_skills_status(self) -> dict[str, Any]:
        from vibefab.frontier import default_frontier_registry
        from vibefab.skills import (
            ORDERED_PHASE_KEYS,
            PHASE_SKILL_CONTRACTS,
            SKILL_CONTRACT_VERSION,
            PhaseSkillStatus,
            RepoSkillValidationReport,
            validate_repo_skills,
        )

        with self._lock:
            repo_full_name = self.config.target_repo
            skills_cfg = self.config.skills
            demo_mode = self.demo_mode
            cfg_snapshot = self.config

        eff_provider, eff_model, eff_effort = self._resolved_onboarding_defaults()
        meta = {
            "repo_full_name": repo_full_name,
            "gate_mode": skills_cfg.gate_mode,
            "onboard_provider": eff_provider,
            "onboard_model": eff_model,
            "onboard_effort": eff_effort,
            "auto_onboard_open_pr": skills_cfg.auto_onboard_open_pr,
            "available_providers": default_frontier_registry.list_providers(),
            "demo_mode": demo_mode,
        }

        if demo_mode:
            report_dict = self._demo_skills_report()
            return {
                **meta,
                "repo_found": True,
                "local_path": None,
                "report": report_dict,
                "summary_line": (
                    "Ready (all required demo skills valid)"
                    if report_dict["ready"]
                    else f"Onboarding needed ({len(report_dict['missing_required'])} missing, no AGENTS.md)"
                ),
            }

        local_path = self._resolve_local_repo_path(repo_full_name)
        if local_path is not None and local_path.is_dir():
            report = validate_repo_skills(local_path, factory_config=cfg_snapshot)
            return {
                **meta,
                "repo_found": True,
                "local_path": str(local_path),
                "report": report.model_dump(mode="json", exclude={"resolved_skills"}),
                "summary_line": report.summary_line(),
            }

        # Repo is not cloned locally yet — surface a clean placeholder so the user can onboard via PR.
        phases = [
            PhaseSkillStatus(
                phase=key,
                canonical_skill_name=PHASE_SKILL_CONTRACTS[key].canonical_skill_name,
                expected_path=PHASE_SKILL_CONTRACTS[key].default_rel_path,
                requirement=PHASE_SKILL_CONTRACTS[key].requirement,
                required=PHASE_SKILL_CONTRACTS[key].requirement == "core",
                status="missing" if PHASE_SKILL_CONTRACTS[key].requirement == "core" else "optional_missing",
                reason="Repository not cloned locally yet — onboard via PR or set Local repositories folder",
                max_chars=PHASE_SKILL_CONTRACTS[key].max_chars,
            )
            for key in ORDERED_PHASE_KEYS
        ]
        missing = [p.phase for p in phases if p.required]
        placeholder = RepoSkillValidationReport(
            ready=False,
            contract_version=SKILL_CONTRACT_VERSION,
            repo_path=repo_full_name,
            detected_stack="generic",
            has_agents_md=False,
            is_greenfield=True,
            has_ui_surfaces=False,
            has_security_surfaces=True,
            merge_enabled=cfg_snapshot.external_uat.enabled,
            phases=phases,
            missing_required=missing,
        )
        return {
            **meta,
            "repo_found": False,
            "local_path": None,
            "report": placeholder.model_dump(mode="json", exclude={"resolved_skills"}),
            "summary_line": "Repository checkout not found locally — use Onboarding Wizard to inspect & open a PR",
        }

    def run_skills_interview_turn(
        self,
        *,
        exchanges: list[dict[str, Any]] | None = None,
        use_frontier: bool = True,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        max_turns: int = 5,
    ) -> dict[str, Any]:
        from vibefab.config import TargetRepoConfig
        from vibefab.skills import (
            OnboardingInterviewExchange,
            RepoSkillValidationReport,
            _offline_interview_bank,
            run_onboarding_interview_turn,
        )

        parsed_exchanges = [
            OnboardingInterviewExchange.model_validate(item) for item in (exchanges or [])
        ]

        with self._lock:
            repo_full_name = self.config.target_repo
            demo_mode = self.demo_mode
            cfg_snapshot = self.config

        local_path = None if demo_mode else self._resolve_local_repo_path(repo_full_name)
        if local_path is not None and local_path.is_dir():
            turn = run_onboarding_interview_turn(
                local_path,
                exchanges=parsed_exchanges,
                factory_config=cfg_snapshot,
                use_frontier=use_frontier,
                provider_name=provider,
                model=model,
                effort=effort,
                max_turns=max_turns,
            )
            return turn.model_dump(mode="json")

        # Demo mode or uncloned remote repo: run guided deterministic Grill Me bank.
        status_payload = self.get_skills_status()
        report = RepoSkillValidationReport.model_validate(status_payload["report"])
        bank = _offline_interview_bank(report, TargetRepoConfig(stack=report.detected_stack))
        turn_num = len(parsed_exchanges) + 1
        locked = [
            f"{(ex.topic + ': ') if ex.topic else ''}{ex.answer.strip()}"
            for ex in parsed_exchanges
            if ex.answer.strip()
        ]
        if len(parsed_exchanges) >= min(max_turns, len(bank)):
            return {
                "done": True,
                "provider": "guided",
                "model": "deterministic-grill",
                "effort": "none",
                "summary": "All key onboarding decisions are locked. Ready to generate AGENTS.md and phase skills.",
                "question": "",
                "topic": "",
                "why_it_matters": "",
                "options": [],
                "recommended_option_id": None,
                "decisions_locked": locked,
                "turn_number": turn_num,
                "max_turns": min(max_turns, len(bank)),
            }
        q = bank[len(parsed_exchanges)]
        return {
            "done": False,
            "provider": "guided",
            "model": "deterministic-grill",
            "effort": "none",
            "summary": f"Question {turn_num} of {min(max_turns, len(bank))}: resolving {q['topic']}.",
            "question": q["question"],
            "topic": q["topic"],
            "why_it_matters": q.get("why_it_matters", ""),
            "options": q.get("options", []),
            "recommended_option_id": q.get("recommended_option_id"),
            "decisions_locked": locked,
            "turn_number": turn_num,
            "max_turns": min(max_turns, len(bank)),
        }

    def onboard_skills(
        self,
        *,
        phases: list[str] | None = None,
        force: bool = False,
        use_frontier: bool = True,
        include_agents_md: bool | None = None,
        interview_exchanges: list[dict[str, Any]] | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        dry_run: bool = False,
        open_pr: bool = False,
    ) -> dict[str, Any]:
        from vibefab.skills import (
            PHASE_SKILL_CONTRACTS,
            OnboardingInterviewExchange,
            _build_scaffold_agents_md,
            _build_scaffold_body,
            _format_skill_markdown,
            onboard_repo_and_open_pr,
            onboard_repo_skills,
        )

        parsed_exchanges = [
            OnboardingInterviewExchange.model_validate(item) for item in (interview_exchanges or [])
        ]

        with self._lock:
            repo_full_name = self.config.target_repo
            demo_mode = self.demo_mode
            cfg_snapshot = self.config

        if demo_mode:
            from vibefab.config import TargetRepoConfig

            demo_cfg = TargetRepoConfig(stack="python")
            demo_before = self.get_skills_status()["report"]
            missing = phases or list(demo_before.get("missing_required") or ["build", "accept", "security_review", "ux_ui_review"])
            previews: dict[str, dict[str, Any]] = {}
            for key in missing:
                c = PHASE_SKILL_CONTRACTS.get(key)
                if c is None:
                    continue
                body = _build_scaffold_body(c, demo_cfg, "AGENTS.md")
                md = _format_skill_markdown(contract=c, description=c.summary, body=body)
                previews[key] = {
                    "phase": key,
                    "name": c.canonical_skill_name,
                    "path": c.default_rel_path,
                    "char_count": len(body),
                    "max_chars": c.max_chars,
                    "markdown": md,
                }
            agents_md = _build_scaffold_agents_md(
                repo_name=repo_full_name,
                target_config=demo_cfg,
                exchanges=parsed_exchanges,
            )
            if not dry_run:
                self._demo_skills_onboarded = True
            updated_status = self.get_skills_status()
            return {
                "provider": provider or ("guided-demo" if use_frontier else "scaffold"),
                "model": model or "demo",
                "effort": effort or "high",
                "used_frontier": use_frontier,
                "dry_run": dry_run,
                "summary": (
                    f"{'Previewed' if dry_run else 'Generated'} {len(previews)} phase skill(s) and AGENTS.md in demo mode."
                ),
                "written_paths": [] if dry_run else ["AGENTS.md", *[p["path"] for p in previews.values()]],
                "generated_agents_md": agents_md,
                "generated_skills": previews,
                "pr_url": "",
                "pr_number": None,
                "branch_name": "",
                "warnings": [],
                "status": updated_status,
            }

        if open_pr and not dry_run:
            orchestrator = FactoryOrchestrator(cfg_snapshot)
            result = onboard_repo_and_open_pr(
                config=cfg_snapshot,
                workspace=orchestrator.workspace,
                github=orchestrator.github,
                phases=phases,
                force=force,
                use_frontier=use_frontier,
                include_agents_md=include_agents_md,
                interview_exchanges=parsed_exchanges or None,
                provider_name=provider,
                model=model,
                effort=effort,
            )
        else:
            local_path = self._resolve_local_repo_path(repo_full_name)
            if local_path is None or not local_path.is_dir():
                raise ValueError(
                    f"No local checkout found for '{repo_full_name}'. "
                    "Enable 'Open Pull Request' to onboard remotely or configure your Local repositories folder."
                )
            result = onboard_repo_skills(
                local_path,
                factory_config=cfg_snapshot,
                phases=phases,
                force=force,
                use_frontier=use_frontier,
                write_files=not dry_run,
                include_agents_md=include_agents_md,
                interview_exchanges=parsed_exchanges or None,
                provider_name=provider,
                model=model,
                effort=effort,
            )

        previews_out: dict[str, dict[str, Any]] = {}
        for phase_key, skill in result.generated_skills.items():
            c = PHASE_SKILL_CONTRACTS[phase_key]
            full_md = _format_skill_markdown(
                contract=c,
                description=skill.description,
                body=skill.instructions,
            )
            previews_out[phase_key] = {
                "phase": phase_key,
                "name": skill.name,
                "path": skill.path or c.default_rel_path,
                "char_count": skill.char_count,
                "max_chars": skill.max_chars,
                "markdown": full_md,
            }

        updated_status = self.get_skills_status()
        if not dry_run:
            self.broadcast(
                {
                    "type": "skills_updated",
                    "repo": repo_full_name,
                    "ready": updated_status["report"]["ready"],
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        return {
            "provider": result.provider,
            "model": result.model,
            "effort": result.effort,
            "used_frontier": result.used_frontier,
            "dry_run": dry_run,
            "summary": result.summary,
            "written_paths": result.written_paths,
            "generated_agents_md": result.generated_agents_md,
            "generated_skills": previews_out,
            "pr_url": result.pr_url,
            "pr_number": result.pr_number,
            "branch_name": result.branch_name,
            "warnings": result.warnings,
            "status": updated_status,
        }

    # ------------------------------------------------------------------
    # Holistic Whole-Repository System Audit
    # ------------------------------------------------------------------

    def _resolve_git_token(self) -> str | None:
        if self.demo_mode:
            return None
        try:
            auth = self.github_auth
            if auth is not None:
                return auth.get_token(repo=self.config.target_repo)
        except Exception:  # noqa: BLE001
            return None
        return None

    def _system_audit_event_cb(self, ev: dict[str, Any]) -> None:
        self.broadcast(ev)

    def _broadcast_system_audit_updated(self, report: Any) -> None:
        self.broadcast(
            {
                "type": "system_audit_updated",
                "audit_id": report.audit_id,
                "target_repo": report.target_repo,
                "status": report.status,
                "overall_grade": report.overall_grade,
                "audit": report.model_dump(),
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )

    def _resolve_system_audit_findings_for_done_issue(
        self,
        target_repo: str,
        issue_number: int,
    ) -> None:
        try:
            updated_reports = self.audit.resolve_system_audit_findings_for_issue(
                target_repo,
                issue_number,
            )
            for updated in updated_reports:
                self._broadcast_system_audit_updated(updated)
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "Could not resolve linked system audit findings for #%s: %s",
                issue_number,
                exc,
            )

    def _maybe_auto_trigger_system_audit(self, summary: RunSummary) -> None:
        if self._pause_controller.is_paused:
            return
        sa_cfg = self.config.system_audit
        if not sa_cfg.enabled or summary.final_status != StatusLabel.DONE:
            return
        repo = summary.target_repo or self.config.target_repo
        if self.system_audit_engine.get_running_audit_id(repo) is not None:
            return

        trigger: str | None = None
        if sa_cfg.auto_trigger_every_n_merges > 0:
            prior = [
                a
                for a in self.audit.list_system_audits(target_repo=repo, limit=10)
                if a.status in {"completed", "running"}
            ]
            since_iso = prior[0].created_at if prior else None
            merged_since = self.audit.count_merged_runs_since(repo, since_iso=since_iso)
            if merged_since >= sa_cfg.auto_trigger_every_n_merges:
                trigger = "periodic"

        if trigger is None and sa_cfg.auto_trigger_on_epic_complete:
            try:
                epic_re = re.compile(r"Parent\s+Epic\s*:\s*#(\d+)", re.IGNORECASE)
                merged_issue = self.github.get_issue(summary.issue_number)
                match = epic_re.search(merged_issue.body or "")
                if match:
                    epic_num = int(match.group(1))
                    all_issues = self.github.list_issues(state="all")
                    siblings = [
                        iss
                        for iss in all_issues
                        if any(int(m.group(1)) == epic_num for m in epic_re.finditer(iss.body or ""))
                    ]
                    if siblings and all(
                        iss.state == "closed" or iss.has_label(StatusLabel.DONE.value)
                        for iss in siblings
                    ):
                        trigger = "epic_complete"
                elif merged_issue.has_label("epic") and merged_issue.state == "closed":
                    trigger = "epic_complete"
            except Exception:  # noqa: BLE001
                trigger = None

        if trigger is None:
            return

        try:
            report, cancel_ev = self.system_audit_engine.start_audit_record(
                target_repo=repo,
                trigger="periodic" if trigger == "periodic" else "epic_complete",
            )
        except RuntimeError:
            return

        thread = threading.Thread(
            target=self.system_audit_engine.execute_prepared_audit,
            args=(report, cancel_ev),
            kwargs={"on_event": self._system_audit_event_cb},
            name=f"vibefab-ui-sysaudit-{report.audit_id}",
            daemon=True,
        )
        thread.start()

    def list_system_audits(
        self,
        *,
        limit: int = 50,
        scope: str = "repo",
    ) -> dict[str, Any]:
        repo = self.config.target_repo
        target_filter = None if scope == "all" else repo
        audits = self.audit.list_system_audits(target_repo=target_filter, limit=limit)
        running_id = self.system_audit_engine.get_running_audit_id(repo)
        prior_completed = [a for a in audits if a.status == "completed" and a.target_repo.lower() == repo.lower()]
        since_iso = prior_completed[0].created_at if prior_completed else None
        merged_since = self.audit.count_merged_runs_since(repo, since_iso=since_iso)
        providers_info = self.system_audit_engine.registry.describe_providers(
            self.config.system_audit.providers
        )
        default_provider = "mock" if self.demo_mode else self.config.system_audit.provider
        default_model = "mock-frontier" if self.demo_mode else self.config.system_audit.model
        return {
            "target_repo": repo,
            "default_branch": self.config.default_branch,
            "running_audit_id": running_id,
            "merged_prs_since_last_audit": merged_since,
            "default_provider": default_provider,
            "default_model": default_model,
            "default_effort": self.config.system_audit.effort,
            "auto_trigger_every_n_merges": self.config.system_audit.auto_trigger_every_n_merges,
            "auto_trigger_on_epic_complete": self.config.system_audit.auto_trigger_on_epic_complete,
            "notify_on_critical_or_high": self.config.system_audit.notify_on_critical_or_high,
            "auto_remediate_enabled": self.config.system_audit.auto_remediate_enabled,
            "auto_remediate_severities": list(self.config.system_audit.auto_remediate_severities),
            "auto_remediate_max_issues_per_audit": self.config.system_audit.auto_remediate_max_issues_per_audit,
            "auto_remediate_queue_label": self.config.system_audit.auto_remediate_queue_label,
            "auto_remediate_priority_label": self.config.system_audit.auto_remediate_priority_label,
            "providers": providers_info,
            "audits": [a.model_dump() for a in audits],
        }

    def _on_system_audit_remediation_published(
        self,
        report: Any,
        issue_numbers: list[int],
    ) -> None:
        self.invalidate_board_cache()
        self._broadcast_board_updated(source="system_audit_auto_remediate")
        self._daemon_wake.set()
        if report.auto_remediation is not None:
            for sid in report.auto_remediation.sessions_created:
                sess = self.refinement_store.get_session(sid)
                if sess is not None:
                    self._broadcast_refinement_session(sess.model_dump(mode="json"))

    def get_system_audit(self, audit_id: str) -> dict[str, Any]:
        report = self.audit.get_system_audit(audit_id)
        if report is None:
            raise KeyError(f"System audit '{audit_id}' not found.")
        return {
            "audit": report.model_dump(),
            "activities": self.system_audit_engine.get_live_activities(audit_id),
        }

    def run_system_audit(
        self,
        *,
        focus_components: list[str] | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        async_run: bool = True,
    ) -> dict[str, Any]:
        if not self.config.system_audit.enabled:
            raise ValueError("Holistic system audit is disabled in configuration (`system_audit.enabled: false`).")
        report, cancel_ev = self.system_audit_engine.start_audit_record(
            target_repo=self.config.target_repo,
            trigger="manual",
            focus_components=focus_components,
            provider=provider,
            model=model,
            effort=effort,
        )
        if not async_run:
            completed = self.system_audit_engine.execute_prepared_audit(
                report,
                cancel_ev,
                on_event=self._system_audit_event_cb,
            )
            return {
                "started": True,
                "audit_id": completed.audit_id,
                "audit": completed.model_dump(),
            }

        def _bg() -> None:
            self.system_audit_engine.execute_prepared_audit(
                report,
                cancel_ev,
                on_event=self._system_audit_event_cb,
            )

        thread = threading.Thread(
            target=_bg,
            name=f"vibefab-sysaudit-{report.audit_id}",
            daemon=True,
        )
        thread.start()
        return {
            "started": True,
            "audit_id": report.audit_id,
            "audit": report.model_dump(),
        }

    def cancel_system_audit(self, audit_id: str) -> dict[str, Any]:
        canceled = self.system_audit_engine.cancel_audit(audit_id)
        return {"audit_id": audit_id, "canceled": canceled}

    def auto_remediate_system_audit(
        self,
        audit_id: str,
        *,
        async_run: bool = False,
    ) -> dict[str, Any]:
        report = self.audit.get_system_audit(audit_id)
        if report is None:
            raise KeyError(f"System audit '{audit_id}' not found.")
        if report.status != "completed":
            raise ValueError(
                f"System audit '{audit_id}' must be completed before auto-remediation (status={report.status})."
            )

        if not async_run:
            updated = self.system_audit_engine.auto_remediate_report(
                report,
                refinement_engine=self.refinement_engine,
                github=self.github,
                force=True,
                on_event=self._system_audit_event_cb,
            )
            return {
                "started": True,
                "audit_id": updated.audit_id,
                "audit": updated.model_dump(),
            }

        def _bg() -> None:
            self.system_audit_engine.auto_remediate_report(
                report,
                refinement_engine=self.refinement_engine,
                github=self.github,
                force=True,
                on_event=self._system_audit_event_cb,
            )

        threading.Thread(
            target=_bg,
            name=f"vibefab-sysaudit-remediate-{audit_id}",
            daemon=True,
        ).start()
        return {
            "started": True,
            "audit_id": report.audit_id,
            "audit": report.model_dump(),
        }

    def send_system_audit_to_refinement(
        self,
        audit_id: str,
        *,
        finding_ids: list[str] | str,
        mode: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        normalized_ids: list[str] | Literal["all_high_critical"]
        if isinstance(finding_ids, str):
            if finding_ids.strip().lower() == "all_high_critical":
                normalized_ids = "all_high_critical"
            else:
                normalized_ids = [finding_ids.strip()]
        else:
            normalized_ids = [str(fid) for fid in finding_ids]

        session, updated_report = self.system_audit_engine.send_findings_to_refinement(
            audit_id,
            finding_ids=normalized_ids,
            refinement_engine=self.refinement_engine,
            mode=mode,
            title=title,
        )
        session_dump = session.model_dump()
        report_dump = updated_report.model_dump()
        self._broadcast_refinement_session(session_dump)
        self.broadcast(
            {
                "type": "system_audit_updated",
                "audit_id": updated_report.audit_id,
                "target_repo": updated_report.target_repo,
                "audit": report_dump,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return {
            "session_id": session.id,
            "session": session_dump,
            "audit": report_dump,
        }

    # ------------------------------------------------------------------
    # Local Plain-English UI Summarizer
    # ------------------------------------------------------------------

    def is_worker_busy(self) -> bool:
        """Return True while a factory pipeline worker is running or factory pause is active."""
        with self._lock:
            return bool(self._worker_running) or self._pause_controller.is_paused

    def lookup_human_summaries(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Batch lookup cached plain-English summaries and clean fallbacks."""
        return {
            "items": self.summarizer.lookup_batch(items),
            "worker_busy": self.is_worker_busy(),
            "summarizer": self.summarizer.get_status(),
        }

    def summarize_human_text(
        self,
        *,
        text: str,
        kind: str = "generic",
        context: str | None = None,
        force: bool = False,
        regenerate: bool = False,
    ) -> dict[str, Any]:
        """Summarize a single verbose UI text block using the local model (cached in SQLite)."""
        result = self.summarizer.summarize(
            text=text,
            kind=kind,
            context=context,
            force=force,
            regenerate=regenerate,
        )
        result["worker_busy"] = self.is_worker_busy()
        return result


