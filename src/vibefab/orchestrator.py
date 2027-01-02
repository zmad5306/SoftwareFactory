"""High-level orchestrator coordinating scheduling, workspaces, LangGraph runs, and polling."""

from __future__ import annotations

import concurrent.futures
import contextlib
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from vibefab.audit import AuditStore
from vibefab.block_resolver import (
    count_prior_block_resolutions,
    execute_block_resolution,
    is_issue_blocked_or_needs_human,
    is_rescoped_tracking_parent,
    select_eligible_block_resolver_issues,
)
from vibefab.config import (
    FactoryConfig,
    ParallelExecutionConfig,
    ResolvedSandboxConfig,
    TargetRepoConfig,
    load_repo_agent_instructions,
    resolve_sandbox_config,
)
from vibefab.coordination import (
    ActiveRunScope,
    FactoryPauseController,
    RepoCoordinator,
    ResumeCheckpointBox,
    RunSuspendedError,
    build_issue_scope,
    build_lineage_graph,
    check_pause_or_cancel,
    coerce_active_run_scope,
    collect_reachable_nodes,
    default_coordinator,
    merge_active_run_scopes,
    run_execution_control,
    run_log_context,
)
from vibefab.frontier import FrontierProvider, FrontierProviderRegistry
from vibefab.github_auth import (
    GitHubAuthProvider,
    create_github_auth_provider,
)
from vibefab.github_client import GitHubControlPlane, RestGitHubClient
from vibefab.graph import (
    PipelineContext,
    execute_issue_pipeline,
    render_status_comment,
)
from vibefab.hw_scheduler import ActiveWorkerSnapshot, HardwareAdmissionController
from vibefab.integrity import run_diff_integrity_guards
from vibefab.issue_parser import branch_name_for_issue, parse_issue_metadata
from vibefab.llm import LiteLLMGateway, LLMGateway
from vibefab.models import (
    GitHubIssue,
    PullRequestInfo,
    RoleName,
    RunRouterDecisions,
    RunSummary,
    ScheduledWorkItem,
    StatusLabel,
    TokenUsage,
)
from vibefab.notifications import NotificationService
from vibefab.pause_store import PauseStore
from vibefab.refinement.engine import RefinementEngine
from vibefab.refinement.store import RefinementStore
from vibefab.rescope.base import RescopeProvider, RescopeProviderRegistry
from vibefab.rescope.executor import (
    execute_rescope,
    is_parent_acceptance_followup,
    parse_split_from,
)
from vibefab.router import evaluate_pre_merge_route
from vibefab.safety import CostBudgetTracker
from vibefab.scheduler import (
    QueueSnapshot,
    ScheduledCandidate,
    build_queue_snapshot,
    select_next_work_items,
    validate_direct_run_eligibility,
)
from vibefab.skills import (
    ONBOARD_BRANCH_NAME,
    SkillGateError,
    onboard_repo_and_open_pr,
    onboard_repo_skills,
    validate_repo_skills,
)
from vibefab.system_audit import AuditTrigger, SystemAuditEngine, SystemAuditReport
from vibefab.uat.base import ExternalUATProvider, UATProviderRegistry
from vibefab.uat.executor import (
    count_prior_uat_rejections,
    execute_external_uat,
    execute_local_auto_merge,
)
from vibefab.workspace.base import WorkspaceHandle, WorkspaceRunner
from vibefab.workspace.docker_runner import (
    DockerWorkspaceRunner,
    prune_orphaned_containers,
)
from vibefab.workspace.git_worktree import (
    GitWorktreeRunner,
    prune_orphaned_worktrees,
)

logger = logging.getLogger(__name__)
_PARENT_EPIC_RE = re.compile(r"Parent\s+Epic\s*:\s*#(\d+)", re.IGNORECASE)


def _default_clone_url(config: FactoryConfig) -> str:
    if config.repo_clone_url:
        return config.repo_clone_url
    web_base = config.github.web_base.rstrip("/")
    return f"{web_base}/{config.target_repo}.git"


def _resolve_candidate_scope(
    cand: ScheduledCandidate,
    *,
    issues_by_number: Mapping[int, GitHubIssue],
    all_issues: Sequence[GitHubIssue] | None,
    candidate_scopes: Mapping[int, ActiveRunScope | Mapping[str, Any]] | None,
) -> ActiveRunScope:
    """Resolve deterministic `ActiveRunScope` for a `ScheduledCandidate`."""
    explicit_raw = candidate_scopes.get(cand.issue_number) if candidate_scopes else None
    base_scope: ActiveRunScope | None = (
        coerce_active_run_scope(explicit_raw) if explicit_raw is not None else None
    )

    derived: ActiveRunScope | None = None
    if cand.work_item is not None:
        derived = build_issue_scope(
            cand.work_item.issue,
            all_issues=all_issues,
            metadata=cand.work_item.metadata,
        )
    elif cand.issue_number in issues_by_number:
        derived = build_issue_scope(
            issues_by_number[cand.issue_number],
            all_issues=all_issues,
        )

    lineage_ancestors = {
        n
        for n in (cand.parent_story, cand.parent_epic)
        if n is not None and n > 0 and n != cand.issue_number
    }
    lineage_parent = cand.parent_story or cand.parent_epic
    if lineage_parent == cand.issue_number:
        lineage_parent = None
    lineage_scope = ActiveRunScope(
        issue_number=cand.issue_number,
        parent_number=lineage_parent,
        ancestor_numbers=frozenset(lineage_ancestors),
    )

    if base_scope is not None:
        merged = merge_active_run_scopes(base_scope, derived)
        return merge_active_run_scopes(merged, lineage_scope)
    if derived is not None:
        return merge_active_run_scopes(derived, lineage_scope)
    return lineage_scope


def _score_scope_overlap(
    cand_scope: ActiveRunScope,
    occupied: Sequence[tuple[ActiveRunScope, str]],
) -> tuple[int, int, list[str], list[str], int | None, str]:
    """Score file/subsystem overlap between `cand_scope` and occupied active/selected scopes.

    Returns `(file_overlap_count, subsystem_overlap_count, shared_files, shared_subsystems,
    primary_conflict_issue, primary_conflict_origin)`.
    Exact file path overlap strictly dominates subsystem-only overlap, which strictly dominates 0.
    """
    shared_files: set[str] = set()
    shared_subsystems: set[str] = set()
    file_conflict_issue: int | None = None
    file_conflict_origin = "active"
    sub_conflict_issue: int | None = None
    sub_conflict_origin = "active"

    for occ_scope, origin in occupied:
        files_hit = cand_scope.path_hints & occ_scope.path_hints
        if files_hit:
            shared_files.update(files_hit)
            if file_conflict_issue is None:
                file_conflict_issue = occ_scope.issue_number
                file_conflict_origin = origin
        subs_hit = cand_scope.subsystems & occ_scope.subsystems
        if subs_hit:
            shared_subsystems.update(subs_hit)
            if sub_conflict_issue is None:
                sub_conflict_issue = occ_scope.issue_number
                sub_conflict_origin = origin

    if file_conflict_issue is not None:
        primary_issue: int | None = file_conflict_issue
        primary_origin = file_conflict_origin
    else:
        primary_issue = sub_conflict_issue
        primary_origin = sub_conflict_origin

    return (
        len(shared_files),
        len(shared_subsystems),
        sorted(shared_files),
        sorted(shared_subsystems),
        primary_issue,
        primary_origin,
    )


def select_non_conflicting_candidates(
    candidates: Sequence[ScheduledCandidate],
    active_scopes: Sequence[ActiveRunScope | Mapping[str, Any]],
    *,
    max_slots: int,
    enforce_parent_child_exclusion: bool = True,
    avoid_file_overlap: bool = True,
    overlap_strict_mode: bool = False,
    all_issues: Sequence[GitHubIssue] | None = None,
    candidate_scopes: Mapping[int, ActiveRunScope | Mapping[str, Any]] | None = None,
    max_local_llm_slots: int | None = None,
) -> list[ScheduledCandidate]:
    """Deterministically select up to `max_slots` candidates minimizing conflicts with active runs.

    - **Hard rule (`enforce_parent_child_exclusion`):** Never dispatches a candidate whose
      `issue_number` is an ancestor or descendant of any currently active run or any candidate
      already selected in the same poll batch.
    - **File/subsystem overlap scoring (`avoid_file_overlap`):** Prefers zero-overlap candidates
      in strict queue order before considering overlapping candidates. Exact file overlap carries
      a strictly higher penalty than subsystem-only overlap.
    - **Strict vs. soft mode (`overlap_strict_mode`):** When `True`, skips overlapping candidates
      and leaves remaining slots idle; when `False`, fills remaining free slots with the lowest-
      overlap candidates (never violating parent/child exclusion).
    """
    if max_slots <= 0 or not candidates:
        return []

    issues_by_number: dict[int, GitHubIssue] = {
        iss.number: iss for iss in (all_issues or ()) if not iss.is_pull_request
    }
    coerced_active: list[ActiveRunScope] = [coerce_active_run_scope(s) for s in active_scopes]
    cand_entries: list[tuple[int, ScheduledCandidate, ActiveRunScope]] = []
    for idx, cand in enumerate(candidates):
        scope = _resolve_candidate_scope(
            cand,
            issues_by_number=issues_by_number,
            all_issues=all_issues,
            candidate_scopes=candidate_scopes,
        )
        cand_entries.append((idx, cand, scope))

    all_known_scopes = [*coerced_active, *(scope for _, _, scope in cand_entries)]
    parents_of, children_of = build_lineage_graph(
        all_issues=all_issues,
        scopes=all_known_scopes,
    )
    ancestors_cache: dict[int, set[int]] = {}
    descendants_cache: dict[int, set[int]] = {}

    def _ancestors_of(num: int) -> set[int]:
        cached = ancestors_cache.get(num)
        if cached is None:
            cached = collect_reachable_nodes(num, parents_of)
            ancestors_cache[num] = cached
        return cached

    def _descendants_of(num: int) -> set[int]:
        cached = descendants_cache.get(num)
        if cached is None:
            cached = collect_reachable_nodes(num, children_of)
            descendants_cache[num] = cached
        return cached

    def _find_parent_child_conflict(
        cand_num: int,
        occupied_list: Sequence[tuple[ActiveRunScope, str]],
    ) -> tuple[int, str, str] | None:
        ancs = _ancestors_of(cand_num)
        descs = _descendants_of(cand_num)
        for occ_scope, origin in occupied_list:
            occ_num = occ_scope.issue_number
            if occ_num in descs:
                return occ_num, origin, "child"
            if occ_num in ancs:
                return occ_num, origin, "parent"
        return None

    selected: list[ScheduledCandidate] = []
    selected_local = 0
    occupied: list[tuple[ActiveRunScope, str]] = [(s, "active") for s in coerced_active]
    occupied_issue_nums: set[int] = {s.issue_number for s in coerced_active}
    remaining = list(cand_entries)
    logged_pc_deferred: set[int] = set()
    logged_strict_deferred: set[int] = set()

    while len(selected) < max_slots and remaining:
        admissible = [
            entry
            for entry in remaining
            if entry[1].issue_number not in occupied_issue_nums
            and not (
                max_local_llm_slots is not None
                and entry[1].requires_local_llm
                and selected_local >= max_local_llm_slots
            )
        ]
        if not admissible:
            break

        if enforce_parent_child_exclusion:
            eligible: list[tuple[int, ScheduledCandidate, ActiveRunScope]] = []
            hard_excluded_nums: set[int] = set()
            for entry in admissible:
                _idx, cand, _scope = entry
                conflict = _find_parent_child_conflict(cand.issue_number, occupied)
                if conflict is not None:
                    conflict_num, origin, relation = conflict
                    hard_excluded_nums.add(cand.issue_number)
                    if cand.issue_number not in logged_pc_deferred:
                        logged_pc_deferred.add(cand.issue_number)
                        logger.info(
                            "Deferring #%d: overlaps %s %s #%d",
                            cand.issue_number,
                            origin,
                            relation,
                            conflict_num,
                        )
                    continue
                eligible.append(entry)
            if hard_excluded_nums:
                remaining = [e for e in remaining if e[1].issue_number not in hard_excluded_nums]
            if not eligible:
                break
        else:
            eligible = admissible

        chosen_entry: tuple[int, ScheduledCandidate, ActiveRunScope]
        if avoid_file_overlap:
            scored: list[
                tuple[
                    tuple[int, ScheduledCandidate, ActiveRunScope],
                    tuple[int, int, list[str], list[str], int | None, str],
                ]
            ] = [(entry, _score_scope_overlap(entry[2], occupied)) for entry in eligible]

            zero_overlap = [pair for pair in scored if pair[1][0] == 0 and pair[1][1] == 0]
            if zero_overlap:
                chosen_entry, _chosen_score = zero_overlap[0]
                chosen_idx, chosen_cand, _chosen_scope = chosen_entry
                for (skip_idx, skip_cand, _skip_scope), skip_score in scored:
                    if skip_idx < chosen_idx and (skip_score[0] > 0 or skip_score[1] > 0):
                        if skip_score[2]:
                            logger.info(
                                "Preferring #%d over #%d to avoid file overlap on %s",
                                chosen_cand.issue_number,
                                skip_cand.issue_number,
                                ", ".join(skip_score[2][:3]),
                            )
                        else:
                            logger.info(
                                "Preferring #%d over #%d to avoid subsystem overlap on %s",
                                chosen_cand.issue_number,
                                skip_cand.issue_number,
                                ", ".join(skip_score[3][:3]),
                            )
                        break
            elif overlap_strict_mode:
                for (_idx, cand, _scope), score in scored:
                    if cand.issue_number in logged_strict_deferred:
                        continue
                    logged_strict_deferred.add(cand.issue_number)
                    overlap_conflict_num = score[4]
                    overlap_conflict_origin = score[5]
                    if score[2]:
                        logger.info(
                            "Deferring #%d: overlaps %s #%s on %s (overlap_strict_mode=True)",
                            cand.issue_number,
                            overlap_conflict_origin,
                            overlap_conflict_num,
                            ", ".join(score[2][:3]),
                        )
                    else:
                        logger.info(
                            "Deferring #%d: overlaps %s #%s in subsystem %s (overlap_strict_mode=True)",
                            cand.issue_number,
                            overlap_conflict_origin,
                            overlap_conflict_num,
                            ", ".join(score[3][:3]),
                        )
                break
            else:
                best_pair = min(
                    scored,
                    key=lambda pair: (pair[1][0], pair[1][1], pair[0][0]),
                )
                chosen_entry, chosen_score = best_pair
                chosen_idx, chosen_cand, _chosen_scope = chosen_entry
                for (skip_idx, skip_cand, _skip_scope), skip_score in scored:
                    if skip_idx < chosen_idx and (skip_score[0], skip_score[1]) > (
                        chosen_score[0],
                        chosen_score[1],
                    ):
                        if skip_score[2]:
                            logger.info(
                                "Preferring #%d over #%d to avoid file overlap on %s",
                                chosen_cand.issue_number,
                                skip_cand.issue_number,
                                ", ".join(skip_score[2][:3]),
                            )
                        elif skip_score[3]:
                            logger.info(
                                "Preferring #%d over #%d to avoid subsystem overlap on %s",
                                chosen_cand.issue_number,
                                skip_cand.issue_number,
                                ", ".join(skip_score[3][:3]),
                            )
                        break
                overlap_kind = "file" if chosen_score[2] else "subsystem"
                overlap_detail = ", ".join((chosen_score[2] or chosen_score[3])[:3])
                logger.debug(
                    "Dispatching #%d despite %s overlap (%s) because no non-overlapping work remains "
                    "(overlap_strict_mode=False)",
                    chosen_cand.issue_number,
                    overlap_kind,
                    overlap_detail,
                )
        else:
            chosen_entry = eligible[0]

        _c_idx, chosen_cand, chosen_scope = chosen_entry
        selected.append(chosen_cand)
        if chosen_cand.requires_local_llm:
            selected_local += 1
        occupied.append((chosen_scope, "selected"))
        occupied_issue_nums.add(chosen_cand.issue_number)
        remaining = [e for e in remaining if e[1].issue_number != chosen_cand.issue_number]

    return selected


class FactoryOrchestrator:
    """Runs single issues, executes the next scheduled item, runs external UAT, or polls GitHub."""

    def __init__(
        self,
        config: FactoryConfig,
        github: GitHubControlPlane | None = None,
        workspace: WorkspaceRunner | None = None,
        gateway: LLMGateway | None = None,
        audit: AuditStore | None = None,
        keep_worktree: bool = False,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        uat_registry: UATProviderRegistry | None = None,
        uat_provider: ExternalUATProvider | None = None,
        rescope_registry: RescopeProviderRegistry | None = None,
        rescope_provider: RescopeProvider | None = None,
        frontier_registry: FrontierProviderRegistry | None = None,
        adversarial_security_provider: FrontierProvider | None = None,
        plan_provider: FrontierProvider | None = None,
        block_resolver_provider: FrontierProvider | None = None,
        auth: GitHubAuthProvider | None = None,
        notifications: NotificationService | None = None,
        system_audit_registry: FrontierProviderRegistry | None = None,
        system_audit_engine: SystemAuditEngine | None = None,
        refinement_engine: RefinementEngine | None = None,
        coordinator: RepoCoordinator | None = None,
        hw_controller: HardwareAdmissionController | None = None,
        in_flight_issues_provider: Callable[[], Collection[int]] | None = None,
        pause_controller: FactoryPauseController | None = None,
        pause_store: PauseStore | None = None,
    ) -> None:
        self.config = config
        self.coordinator: RepoCoordinator = coordinator or default_coordinator()
        self.pause_store: PauseStore = pause_store or PauseStore(config.state_dir)
        self.pause_controller: FactoryPauseController = (
            pause_controller or FactoryPauseController()
        )
        if pause_controller is None:
            saved_pause = self.pause_store.load()
            if saved_pause.get("paused") or saved_pause.get("paused_runs"):
                self.pause_controller.restore_from_disk(
                    paused=bool(saved_pause.get("paused", False)),
                    paused_at=saved_pause.get("paused_at"),
                    reason=str(saved_pause.get("reason") or ""),
                    persisted_runs=saved_pause.get("paused_runs"),
                )
        self.hw_controller: HardwareAdmissionController | None = hw_controller
        self._external_in_flight_provider = in_flight_issues_provider
        self._pool_lock = threading.RLock()
        self._active_workers: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self.auth: GitHubAuthProvider | None = auth
        if self.auth is None and github is None:
            self.auth = create_github_auth_provider(config)

        self.github: GitHubControlPlane = github or RestGitHubClient(
            repo=config.target_repo,
            auth=self.auth,
            api_base=config.github.api_base,
        )

        git_token_provider: Callable[[], str | None] | None = None
        git_author_provider: Callable[[], tuple[str, str]] | None = None
        if self.auth is not None and self.auth.mode == "app":
            app_auth = self.auth
            target_repo = config.target_repo
            git_token_provider = lambda: app_auth.get_token(repo=target_repo)  # noqa: E731
            git_author_provider = app_auth.get_git_author

        self._injected_workspace = workspace is not None
        self.workspace: WorkspaceRunner = workspace or GitWorktreeRunner(
            clone_url=_default_clone_url(config),
            workspaces_dir=config.workspaces_dir,
            repo_slug=config.target_repo,
            git_token_provider=git_token_provider,
            git_author_provider=git_author_provider,
        )
        self.gateway: LLMGateway = gateway or LiteLLMGateway()
        self.audit = audit or AuditStore(
            db_path=config.audit_db_path,
            artifacts_dir=config.audit_artifacts_dir,
        )
        self.keep_worktree = keep_worktree
        self.on_event = on_event
        self.uat_registry = uat_registry
        self.uat_provider = uat_provider
        self.rescope_registry = rescope_registry
        self.rescope_provider = rescope_provider
        self.frontier_registry = frontier_registry
        self.adversarial_security_provider = adversarial_security_provider
        self.plan_provider = plan_provider
        self.block_resolver_provider = block_resolver_provider
        self.notifications = notifications or NotificationService(
            audit=self.audit,
            config_provider=lambda: self.config.notifications,
            on_notification=lambda notif: self._emit("notification", notification=notif),
        )
        self.refinement_store = RefinementStore(db_path=self.audit.db_path)

        def _resolve_repo_for_refinement(repo_name: str) -> Path | None:
            slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", repo_name.strip("/")) or "repo"
            for cand in (
                self.config.audit_worktrees_dir / slug,
                self.config.refinement_worktrees_dir / slug,
                self.config.workspaces_dir / slug / "repo",
            ):
                if (cand / ".git").exists():
                    return cand
            return None

        self.refinement_engine = refinement_engine or RefinementEngine(
            config=self.config,
            store=self.refinement_store,
            github_provider=lambda: self.github,
            repo_path_resolver=_resolve_repo_for_refinement,
            audit_store=self.audit,
            registry=frontier_registry or system_audit_registry,
            local_gateway=self.gateway,
        )
        self.system_audit = system_audit_engine or SystemAuditEngine(
            config=self.config,
            audit_store=self.audit,
            registry=system_audit_registry,
            notifications=self.notifications,
            git_token_provider=git_token_provider,
            refinement_engine=self.refinement_engine,
            github_provider=lambda: self.github,
        )

    def _resolve_workspace_for_run(
        self,
        handle: WorkspaceHandle,
        target_config: TargetRepoConfig,
        *,
        run_id: str,
    ) -> tuple[WorkspaceRunner, ResolvedSandboxConfig]:
        """Select DockerWorkspaceRunner vs GitWorktreeRunner from resolved sandbox configuration."""
        sandbox_cfg = resolve_sandbox_config(
            self.config.sandbox,
            target_config.sandbox,
            stack=target_config.stack,
        )
        if self._injected_workspace:
            eff_cfg = getattr(self.workspace, "sandbox_config", sandbox_cfg)
            handle.sandbox_backend = (
                eff_cfg.backend
                if getattr(self.workspace, "is_containerized", False)
                else sandbox_cfg.backend
            )
            handle.sandbox_services = (
                list(eff_cfg.active_service_names)
                if getattr(self.workspace, "is_containerized", False)
                else list(sandbox_cfg.active_service_names)
            )
            return self.workspace, sandbox_cfg

        if sandbox_cfg.is_containerized and isinstance(self.workspace, GitWorktreeRunner):
            docker_runner = DockerWorkspaceRunner(
                git_runner=self.workspace,
                sandbox_config=sandbox_cfg,
                repo_slug=self.config.target_repo,
                run_id=run_id,
            )
            handle.sandbox_backend = sandbox_cfg.backend
            handle.sandbox_services = list(sandbox_cfg.active_service_names)
            return docker_runner, sandbox_cfg

        handle.sandbox_backend = "worktree"
        handle.sandbox_services = []
        return self.workspace, sandbox_cfg

    def _parallel_config(self) -> ParallelExecutionConfig:
        parallel = getattr(self.config, "parallel", None)
        if isinstance(parallel, ParallelExecutionConfig):
            return parallel
        return ParallelExecutionConfig()

    def get_in_flight_issues(self) -> set[int]:
        """Return issue numbers currently executing or durably paused in this orchestrator."""
        with self._pool_lock:
            result = {
                int(slot["issue_number"])
                for slot in self._active_workers.values()
                if slot.get("issue_number") is not None
            }
        pause_ctrl = getattr(self, "pause_controller", None)
        if pause_ctrl is not None:
            for item in pause_ctrl.snapshot().get("waiting_runs") or []:
                num = item.get("issue_number")
                if isinstance(num, int):
                    result.add(num)
        ext_provider = getattr(self, "_external_in_flight_provider", None)
        if ext_provider is not None:
            with contextlib.suppress(Exception):
                result.update(int(n) for n in ext_provider())
        return result

    def get_active_worker_snapshots(self) -> list[ActiveWorkerSnapshot]:
        """Return lightweight snapshots of active (including paused) workers for hardware admission."""
        with self._pool_lock:
            snaps = [
                ActiveWorkerSnapshot(
                    run_id=rid,
                    issue_number=int(slot["issue_number"]),
                    current_stage=str(slot.get("current_stage") or "starting"),
                    active_tier=(
                        str(slot["active_tier"]) if slot.get("active_tier") is not None else None
                    ),
                )
                for rid, slot in self._active_workers.items()
            ]
            seen_rids = set(self._active_workers.keys())
        pause_ctrl = getattr(self, "pause_controller", None)
        if pause_ctrl is not None:
            for item in pause_ctrl.snapshot().get("waiting_runs") or []:
                rid = str(item.get("run_id") or "")
                num = item.get("issue_number")
                if rid and rid not in seen_rids and isinstance(num, int):
                    seen_rids.add(rid)
                    snaps.append(
                        ActiveWorkerSnapshot(
                            run_id=rid,
                            issue_number=num,
                            current_stage=str(item.get("stage") or "workspace_prep"),
                            active_tier=None,
                        )
                    )
        return snaps

    def cancel_run(self, run_id: str) -> bool:
        """Request cooperative cancellation of an active run by `run_id`."""
        with self._pool_lock:
            ev = self._cancel_events.get(run_id)
            if ev is None:
                return False
            ev.set()
        pause_ctrl = getattr(self, "pause_controller", None)
        if pause_ctrl is not None:
            pause_ctrl.clear_run_pause(run_id)
            pause_ctrl.wake_all()
        return True

    def _get_pause_controller(self) -> FactoryPauseController:
        ctrl = getattr(self, "pause_controller", None)
        if ctrl is None:
            ctrl = FactoryPauseController()
            self.pause_controller = ctrl
        return ctrl

    def _get_pause_store(self) -> PauseStore | None:
        store = getattr(self, "pause_store", None)
        if store is None:
            cfg = getattr(self, "config", None)
            state_dir = getattr(cfg, "state_dir", None) if cfg is not None else None
            if state_dir is not None:
                store = PauseStore(state_dir)
                self.pause_store = store
        return store

    def pause(
        self,
        reason: str = "",
        *,
        auto_resume_on_start: bool = False,
    ) -> dict[str, Any]:
        """Pause all active workers at the next safe turn/step and stop dispatching new work."""
        self._get_pause_controller().pause(reason=reason)
        state = self.get_pause_state()
        store = self._get_pause_store()
        if store is not None:
            store.set_paused(
                True,
                paused_at=state.get("paused_at"),
                reason=str(state.get("reason") or ""),
                auto_resume_on_start=auto_resume_on_start,
            )
        self._emit("factory_pause_state", pause=state)
        return state

    def resume(self) -> dict[str, Any]:
        """Resume factory-wide pause and wake non-individually-paused workers."""
        self._get_pause_controller().resume()
        store = self._get_pause_store()
        if store is not None:
            store.set_paused(False, clear_runs=False)
        state = self.get_pause_state()
        self._emit("factory_pause_state", pause=state)
        return state

    def pause_run(self, run_id: str, reason: str = "") -> dict[str, Any]:
        """Cooperatively pause a single active run at the next safe turn/step while keeping its parallel slot."""
        rid = (run_id or "").strip()
        if not rid:
            raise KeyError("Missing run_id")
        with self._pool_lock:
            if rid not in self._active_workers:
                raise KeyError(f"Active run '{rid}' not found")
        self._get_pause_controller().pause_run(rid, reason=reason)
        state = self.get_pause_state()
        self._emit("factory_pause_state", pause=state)
        return state

    def resume_run(self, run_id: str) -> dict[str, Any]:
        """Resume a single individually paused active run."""
        rid = (run_id or "").strip()
        if not rid:
            raise KeyError("Missing run_id")
        pause_ctrl = self._get_pause_controller()
        if pause_ctrl.is_paused:
            raise RuntimeError("Factory is paused — resume the factory before resuming individual runs.")
        with self._pool_lock:
            if rid not in self._active_workers:
                raise KeyError(f"Active run '{rid}' not found")
        pause_ctrl.resume_run(rid)
        store = self._get_pause_store()
        if store is not None:
            store.remove_paused_run(rid)
        state = self.get_pause_state()
        self._emit("factory_pause_state", pause=state)
        return state

    def graceful_shutdown_drain(
        self,
        *,
        reason: str = "Graceful shutdown (SIGTERM)",
        timeout_seconds: float | None = None,
        stop_event: threading.Event | None = None,
        abort_event: threading.Event | None = None,
    ) -> bool:
        """Pause active daemon workers, wait for checkpoints to park, suspend cleanly, and signal stop."""
        pause_ctrl = self._get_pause_controller()
        store = self._get_pause_store()
        eff_timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(self.config.guardrails.graceful_shutdown_timeout_seconds)
        )

        def _active_ids() -> list[str]:
            with self._pool_lock:
                return list(self._active_workers.keys())

        already_paused = pause_ctrl.is_paused
        active_now = _active_ids()

        if not already_paused and not active_now:
            if stop_event is not None:
                stop_event.set()
            return True

        if not already_paused:
            logger.info(
                "Daemon graceful shutdown (%s): draining %d active worker(s) with auto_resume_on_start=True "
                "(timeout=%.1fs)...",
                reason,
                len(active_now),
                eff_timeout,
            )
            self.pause(reason=reason, auto_resume_on_start=True)
        else:
            logger.info(
                "Daemon graceful shutdown while already paused (%s): preserving manual pause state.",
                reason,
            )

        all_parked = pause_ctrl.wait_until_all_parked(
            _active_ids,
            timeout=eff_timeout,
            abort_event=abort_event,
        )
        if not all_parked:
            logger.warning(
                "Daemon graceful shutdown drain timed out after %.1fs; cancelling remaining unparked worker(s).",
                eff_timeout,
            )
            parked_ids = set(pause_ctrl.snapshot().get("paused_run_ids") or [])
            with self._pool_lock:
                for rid in list(self._active_workers.keys()):
                    if rid not in parked_ids:
                        ev = self._cancel_events.get(rid)
                        if ev is not None:
                            ev.set()

        if store is not None and not already_paused:
            snap = pause_ctrl.snapshot()
            store.set_paused(
                True,
                paused_at=snap.get("paused_at"),
                reason=str(snap.get("reason") or reason),
                auto_resume_on_start=True,
                daemon_was_running=True,
                daemon_interval_seconds=self.config.poll_interval_seconds,
                daemon_profile=self.config.active_profile,
            )

        pause_ctrl.suspend_for_shutdown()
        if stop_event is not None:
            stop_event.set()
        return all_parked

    def get_pause_state(self) -> dict[str, Any]:
        """Return current factory-wide pause state including parked vs in-flight workers."""
        with self._pool_lock:
            active_ids = list(self._active_workers.keys())
        return self._get_pause_controller().snapshot(active_run_ids=active_ids)

    @staticmethod
    def _extract_event_files_to_modify(payload: Mapping[str, Any]) -> list[str]:
        """Extract concrete `files_to_modify` paths from a Plan completion or scope-update event."""
        files: list[str] = []
        raw_direct = payload.get("files_to_modify")
        if isinstance(raw_direct, list):
            files.extend(str(f) for f in raw_direct if isinstance(f, str) and f.strip())
        structured = payload.get("structured_output")
        if isinstance(structured, Mapping):
            raw_nested = structured.get("files_to_modify")
            if isinstance(raw_nested, list):
                files.extend(str(f) for f in raw_nested if isinstance(f, str) and f.strip())
            raw_steps = structured.get("build_steps")
            if isinstance(raw_steps, list):
                for step_obj in raw_steps:
                    if isinstance(step_obj, Mapping):
                        step_files = step_obj.get("files_to_modify")
                        if isinstance(step_files, list):
                            files.extend(
                                str(f) for f in step_files if isinstance(f, str) and f.strip()
                            )
        return files

    @classmethod
    def _apply_scope_to_slot_unlocked(
        cls,
        slot: dict[str, Any],
        *,
        scope: ActiveRunScope | None = None,
        extra_files: Collection[str] = (),
        extra_subsystems: Collection[str] = (),
    ) -> None:
        current = coerce_active_run_scope(slot)
        if extra_subsystems:
            sub_update = ActiveRunScope(
                issue_number=current.issue_number,
                subsystems=frozenset(str(s).strip() for s in extra_subsystems if str(s).strip()),
            )
            current = merge_active_run_scopes(current, sub_update)
        merged = merge_active_run_scopes(current, scope, extra_files=extra_files)
        slot.update(merged.to_worker_fields())

    @classmethod
    def _update_worker_slot_from_event_unlocked(
        cls,
        slot: dict[str, Any],
        event_type: str,
        payload: Mapping[str, Any],
    ) -> None:
        if event_type == "stage_started" and payload.get("stage"):
            slot["current_stage"] = str(payload["stage"])
            if payload.get("tier"):
                slot["active_tier"] = str(payload["tier"])
        elif event_type == "stage_completed":
            if payload.get("stage"):
                slot["current_stage"] = str(payload["stage"])
            stage_or_role = str(payload.get("stage") or payload.get("role") or "").strip().lower()
            if stage_or_role in {"plan", "architect"}:
                planned_files = cls._extract_event_files_to_modify(payload)
                if planned_files:
                    cls._apply_scope_to_slot_unlocked(slot, extra_files=planned_files)
        elif event_type == "workspace_prep" and payload.get("phase"):
            slot["current_stage"] = "workspace_prep"
        elif event_type == "parent_acceptance_started":
            slot["current_stage"] = "parent_accept"
            slot["active_tier"] = "frontier"
        elif event_type == "router_decision":
            decision = payload.get("decision")
            if isinstance(decision, dict):
                route = str(decision.get("route") or "")
                if route.startswith("frontier_"):
                    slot["active_tier"] = "frontier"
                elif route == "local_auto_merge":
                    slot["active_tier"] = "deterministic"
                elif route.startswith("local_") or route == "multi_step_local_build":
                    slot["active_tier"] = "local"
                raw_subs = decision.get("subsystems")
                if isinstance(raw_subs, list) and raw_subs:
                    cls._apply_scope_to_slot_unlocked(
                        slot,
                        extra_subsystems=[str(s) for s in raw_subs if isinstance(s, str)],
                    )

    def update_active_worker_scope(
        self,
        run_id: str,
        *,
        files_to_modify: Collection[str] | None = None,
        parent_number: int | None = None,
        child_numbers: Collection[int] | None = None,
    ) -> None:
        """Refine an in-flight worker's tracked `{path_hints, subsystems, parent_number, child_numbers}`."""
        pool_lock = getattr(self, "_pool_lock", None)
        if pool_lock is None:
            return
        with pool_lock:
            slot = self._active_workers.get(run_id)
            if slot is None:
                return
            update_scope = ActiveRunScope(
                issue_number=int(slot["issue_number"]),
                parent_number=parent_number,
                child_numbers=frozenset(int(c) for c in (child_numbers or ()) if int(c) > 0),
            )
            self._apply_scope_to_slot_unlocked(
                slot,
                scope=update_scope,
                extra_files=files_to_modify or (),
            )

    def get_active_run_scopes(
        self,
        *,
        all_issues: Sequence[GitHubIssue] | None = None,
    ) -> list[ActiveRunScope]:
        """Return deterministic `ActiveRunScope` entries for all currently active/in-flight workers."""
        issues_by_num: dict[int, GitHubIssue] = {
            iss.number: iss for iss in (all_issues or ()) if not iss.is_pull_request
        }
        scopes_by_issue: dict[int, ActiveRunScope] = {}

        pool_lock = getattr(self, "_pool_lock", None)
        if pool_lock is not None:
            with pool_lock:
                worker_slots = [dict(slot) for slot in self._active_workers.values()]
        else:
            worker_slots = []

        for slot in worker_slots:
            if slot.get("issue_number") is None:
                continue
            slot_scope = coerce_active_run_scope(slot)
            board_issue = issues_by_num.get(slot_scope.issue_number)
            if board_issue is not None:
                board_scope = build_issue_scope(board_issue, all_issues=all_issues)
                slot_scope = merge_active_run_scopes(slot_scope, board_scope)
            existing = scopes_by_issue.get(slot_scope.issue_number)
            scopes_by_issue[slot_scope.issue_number] = (
                merge_active_run_scopes(existing, slot_scope) if existing is not None else slot_scope
            )

        for issue_num in self.get_in_flight_issues():
            if issue_num in scopes_by_issue:
                continue
            board_issue = issues_by_num.get(issue_num)
            if board_issue is not None:
                scopes_by_issue[issue_num] = build_issue_scope(board_issue, all_issues=all_issues)
            else:
                scopes_by_issue[issue_num] = ActiveRunScope(issue_number=issue_num)

        return [scopes_by_issue[num] for num in sorted(scopes_by_issue)]

    def _emit(self, event_type: str, **payload: Any) -> None:
        rid = payload.get("run_id")
        if isinstance(rid, str) and rid:
            pool_lock = getattr(self, "_pool_lock", None)
            if pool_lock is not None:
                with pool_lock:
                    slot = self._active_workers.get(rid)
                    if slot is not None:
                        self._update_worker_slot_from_event_unlocked(slot, event_type, payload)
        if self.on_event is None:
            return
        try:
            self.on_event(
                {
                    "type": event_type,
                    "timestamp": datetime.now(UTC).isoformat(),
                    **payload,
                }
            )
        except Exception:  # noqa: BLE001
            logger.debug("Ignoring orchestrator event listener error for %s", event_type, exc_info=True)

    def queue_status(self) -> QueueSnapshot:
        issues = self.github.list_issues(state="all")
        open_prs = self.github.list_open_prs()
        return build_queue_snapshot(
            issues,
            open_prs=open_prs,
            in_flight_issues=self.get_in_flight_issues(),
            story_affinity=self._parallel_config().story_affinity_enabled,
        )

    def _make_worker_event_callback(self, run_id: str) -> Callable[[dict[str, Any]], None]:
        """Wrap `self.on_event` so active worker stage/tier/scope tracking stays up to date."""
        parent_cb = self.on_event

        def _cb(event: dict[str, Any]) -> None:
            ev_type = str(event.get("type") or "")
            pool_lock = getattr(self, "_pool_lock", None)
            if pool_lock is not None:
                with pool_lock:
                    slot = self._active_workers.get(run_id)
                    if slot is not None:
                        self._update_worker_slot_from_event_unlocked(slot, ev_type, event)
            if parent_cb is not None:
                try:
                    parent_cb(event)
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "Ignoring orchestrator event listener error for %s", ev_type, exc_info=True
                    )

        return _cb

    def _register_active_worker(
        self,
        *,
        run_id: str,
        issue_number: int,
        current_stage: str,
        active_tier: str | None = None,
        cancel_event: threading.Event | None = None,
        issue: GitHubIssue | None = None,
        all_issues: Sequence[GitHubIssue] | None = None,
        scope: ActiveRunScope | None = None,
    ) -> threading.Event:
        ev = cancel_event or threading.Event()
        computed_scope = scope
        if computed_scope is None and issue is not None:
            computed_scope = build_issue_scope(issue, all_issues=all_issues)
        if computed_scope is None:
            computed_scope = ActiveRunScope(issue_number=issue_number)

        pool_lock = getattr(self, "_pool_lock", None)
        if pool_lock is not None:
            with pool_lock:
                existing_slot = self._active_workers.get(run_id)
                if existing_slot is not None and existing_slot.get("issue_number") == issue_number:
                    merged_scope = merge_active_run_scopes(
                        coerce_active_run_scope(existing_slot),
                        computed_scope,
                    )
                else:
                    merged_scope = computed_scope
                self._active_workers[run_id] = {
                    "run_id": run_id,
                    "current_stage": current_stage,
                    "active_tier": active_tier,
                    **merged_scope.to_worker_fields(),
                }
                self._cancel_events[run_id] = ev
        return ev

    def _unregister_active_worker(self, run_id: str) -> None:
        pool_lock = getattr(self, "_pool_lock", None)
        if pool_lock is not None:
            with pool_lock:
                self._active_workers.pop(run_id, None)
                self._cancel_events.pop(run_id, None)

    def _prepare_issue_workspace_compat(
        self,
        *,
        issue_number: int,
        branch_name: str,
        base_branch: str,
        is_rework: bool,
        resume_existing: bool = False,
    ) -> WorkspaceHandle:
        if resume_existing:
            try:
                return self.workspace.prepare_issue_workspace(  # type: ignore[call-arg]
                    issue_number=issue_number,
                    branch_name=branch_name,
                    base_branch=base_branch,
                    is_rework=is_rework,
                    resume_existing=True,
                )
            except TypeError:
                pass
        return self.workspace.prepare_issue_workspace(
            issue_number=issue_number,
            branch_name=branch_name,
            base_branch=base_branch,
            is_rework=is_rework,
        )

    def _prepare_review_workspace_compat(
        self,
        *,
        issue_number: int,
        branch_name: str,
        base_branch: str,
        resume_existing: bool = False,
    ) -> WorkspaceHandle:
        if resume_existing:
            try:
                return self.workspace.prepare_review_workspace(  # type: ignore[call-arg]
                    issue_number=issue_number,
                    branch_name=branch_name,
                    base_branch=base_branch,
                    resume_existing=True,
                )
            except TypeError:
                pass
        return self.workspace.prepare_review_workspace(
            issue_number=issue_number,
            branch_name=branch_name,
            base_branch=base_branch,
        )

    def _checkpoint_worktree_for_pause(
        self,
        workspace: WorkspaceRunner,
        handle: WorkspaceHandle | None,
        *,
        issue_number: int,
        stage: str,
        detail: str,
    ) -> None:
        """Best-effort local WIP commit (+ optional push) when parking a run on pause."""
        if handle is None:
            return
        try:
            if workspace.find_unresolved_conflicts(handle):
                return
            short_detail = (detail or stage or "paused").strip().splitlines()[0][:100]
            committed = workspace.commit_all(
                handle,
                f"wip(pause): {short_detail} (#{issue_number})",
            )
            if committed and self.config.guardrails.push_checkpoints_to_remote:
                try:
                    workspace.push_branch(handle)
                except Exception as push_exc:  # noqa: BLE001
                    logger.debug(
                        "Best-effort remote pause checkpoint push skipped for #%d: %s",
                        issue_number,
                        push_exc,
                    )
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "Best-effort worktree pause commit skipped for issue #%d: %s",
                issue_number,
                exc,
            )

    def _execute_work_item(
        self,
        work_item: ScheduledWorkItem,
        *,
        skip_external_uat: bool = False,
        uat_provider_name: str | None = None,
        uat_model: str | None = None,
        uat_effort: str | None = None,
        uat_skill: str | None = None,
        bypass_plan_cache: bool = False,
        run_id: str | None = None,
        cancel_event: threading.Event | None = None,
        resume_metadata: dict[str, Any] | None = None,
    ) -> RunSummary:
        # Refresh full issue (including comments) and open PR review comments.
        issue = self.github.get_issue(work_item.issue.number)
        metadata = parse_issue_metadata(issue)
        existing_pr = self.github.find_open_pr_for_issue(issue.number)
        is_resume = resume_metadata is not None
        is_rework = (
            bool(resume_metadata.get("is_rework"))
            if (resume_metadata is not None and "is_rework" in resume_metadata)
            else (work_item.is_rework or issue.has_label(StatusLabel.CHANGES_REQUESTED.value))
        )

        saved_branch = str((resume_metadata or {}).get("branch_name") or "").strip()
        branch_name = (
            saved_branch
            or (
                existing_pr.head_branch
                if existing_pr is not None
                else branch_name_for_issue(issue.number, issue.title)
            )
        )
        run_id = run_id or str((resume_metadata or {}).get("run_id") or "").strip() or (
            f"issue-{issue.number}-"
            f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-"
            f"{uuid.uuid4().hex[:6]}"
        )
        eff_cancel_event = self._register_active_worker(
            run_id=run_id,
            issue_number=issue.number,
            current_stage=str((resume_metadata or {}).get("stage") or "workspace_prep"),
            active_tier=None,
            cancel_event=cancel_event,
            issue=issue,
        )
        worker_on_event = self._make_worker_event_callback(run_id)
        pause_store = self._get_pause_store()

        budget = CostBudgetTracker(self.config.guardrails)
        if is_resume and isinstance((resume_metadata or {}).get("budget"), dict):
            budget.restore_state(resume_metadata["budget"])  # type: ignore[index]

        turn_cp_payload: dict[str, Any] | None = None
        if is_resume:
            raw_turn_cp = (resume_metadata or {}).get("turn_checkpoint")
            if isinstance(raw_turn_cp, dict):
                turn_cp_payload = dict(raw_turn_cp)
            elif pause_store is not None:
                turn_cp_payload = pause_store.load_turn_checkpoint(run_id)
        resume_box = ResumeCheckpointBox(turn_cp_payload) if turn_cp_payload is not None else None

        handle_ref: list[WorkspaceHandle | None] = [None]
        active_ws_ref: list[WorkspaceRunner] = [self.workspace]

        def _save_pause_checkpoint(
            parked_stage: str,
            parked_detail: str,
            turn_cp: dict[str, Any] | None,
        ) -> None:
            self._checkpoint_worktree_for_pause(
                active_ws_ref[0],
                handle_ref[0],
                issue_number=issue.number,
                stage=parked_stage,
                detail=parked_detail,
            )
            if pause_store is None:
                return
            wt_path = (
                str(handle_ref[0].worktree_path)
                if handle_ref[0] is not None
                else str((resume_metadata or {}).get("worktree_path") or "")
            )
            pause_store.upsert_paused_run(
                run_id,
                {
                    "kind": "issue",
                    "target_repo": self.config.target_repo,
                    "issue_number": issue.number,
                    "issue_title": issue.title,
                    "branch_name": branch_name,
                    "base_branch": self.config.default_branch,
                    "is_rework": bool(is_rework),
                    "profile": self.config.active_profile,
                    "stage": parked_stage,
                    "detail": parked_detail,
                    "worktree_path": wt_path,
                    "paused_at": datetime.now(UTC).isoformat(),
                    "individually_paused": self._get_pause_controller().is_run_individually_paused(
                        run_id
                    ),
                    "budget": budget.snapshot_state(),
                    "run_kwargs": {
                        "skip_external_uat": skip_external_uat,
                        "uat_provider_name": uat_provider_name,
                        "uat_model": uat_model,
                        "uat_effort": uat_effort,
                        "uat_skill": uat_skill,
                        "bypass_plan_cache": bypass_plan_cache,
                    },
                },
                turn_checkpoint=turn_cp,
            )

        split_from = parse_split_from(issue)
        parent_followup = is_parent_acceptance_followup(issue)
        try:
            prior_run_count = len(
                self.audit.list_runs_for_issue_chronological(
                    issue.number,
                    limit=50,
                    target_repo=self.config.target_repo,
                )
            )
        except Exception:  # noqa: BLE001
            prior_run_count = 0

        suspended = False
        try:
            with (
                run_log_context(run_id=run_id, issue_number=issue.number),
                run_execution_control(
                    run_id=run_id,
                    issue_number=issue.number,
                    pause_controller=getattr(self, "pause_controller", None),
                    cancel_event=eff_cancel_event,
                    budget=budget,
                    on_event=worker_on_event,
                    checkpoint_saver=_save_pause_checkpoint,
                    resume_checkpoint=resume_box,
                ),
            ):
                self._emit(
                    "workspace_prep",
                    run_id=run_id,
                    issue_number=issue.number,
                    issue_title=issue.title,
                    branch_name=branch_name,
                    is_rework=is_rework,
                    resumed=is_resume,
                    existing_pr_number=(existing_pr.number if existing_pr is not None else None),
                    split_from=split_from,
                    is_parent_acceptance_followup=parent_followup,
                    prior_run_count=prior_run_count,
                    profile=self.config.active_profile,
                    max_rework_cycles=self.config.guardrails.max_rework_cycles,
                    max_stagnant_cycles=self.config.guardrails.max_stagnant_cycles,
                    max_wall_time_seconds=self.config.guardrails.max_wall_time_seconds,
                    max_tokens=self.config.guardrails.max_tokens_per_issue,
                    max_cost_usd=self.config.guardrails.max_cost_usd_per_issue,
                    phase="preparing_worktree",
                    message=(
                        f"Restoring paused git worktree ({branch_name})..."
                        if is_resume
                        else f"Preparing isolated git worktree ({branch_name})..."
                    ),
                )
                check_pause_or_cancel(
                    stage="workspace_prep",
                    detail="Paused before preparing git worktree",
                )

                handle = self._prepare_issue_workspace_compat(
                    issue_number=issue.number,
                    branch_name=branch_name,
                    base_branch=self.config.default_branch,
                    is_rework=is_rework,
                    resume_existing=is_resume,
                )
                handle_ref[0] = handle

                active_workspace: WorkspaceRunner = self.workspace
                try:
                    target_config = TargetRepoConfig.load_or_detect(
                        handle.worktree_path,
                        override_path=self.config.target_repo_config_override,
                    )
                    active_workspace, sandbox_cfg = self._resolve_workspace_for_run(
                        handle,
                        target_config,
                        run_id=run_id,
                    )
                    active_ws_ref[0] = active_workspace
                    instructions_source, instructions_text = load_repo_agent_instructions(
                        handle.worktree_path
                    )
                    skill_report = validate_repo_skills(
                        handle.worktree_path,
                        target_config,
                        factory_config=self.config,
                    )
                    phase_skills = dict(skill_report.resolved_skills)
                    gate_mode = self.config.skills.gate_mode
                    if not skill_report.ready:
                        missing_list = skill_report.missing_required + skill_report.invalid_required
                        if gate_mode == "strict":
                            raise SkillGateError(
                                f"Repository '{self.config.target_repo}' failed the Phase Skill Gate "
                                f"({skill_report.summary_line()}; missing/invalid: {', '.join(missing_list)}). "
                                "Run `vibefab skills onboard` (or use the Web UI Onboarding Wizard) to create them.",
                                report=skill_report,
                            )
                        if gate_mode == "auto_onboard":
                            logger.info(
                                "Auto-onboarding missing phase skills (%s) for %s via frontier provider '%s'...",
                                ", ".join(missing_list),
                                self.config.target_repo,
                                self.config.skills.onboard_provider,
                            )
                            self._emit(
                                "workspace_prep",
                                run_id=run_id,
                                issue_number=issue.number,
                                issue_title=issue.title,
                                branch_name=branch_name,
                                phase="onboarding_skills",
                                message=(
                                    f"Onboarding missing phase skills ({', '.join(missing_list)}) "
                                    f"with {self.config.skills.onboard_provider}..."
                                ),
                            )
                            try:
                                onboard_res = onboard_repo_skills(
                                    handle.worktree_path,
                                    target_config=target_config,
                                    factory_config=self.config,
                                    write_files=False,
                                )
                                phase_skills.update(onboard_res.generated_skills)
                                skill_report = onboard_res.validation_after
                                if onboard_res.generated_agents_md and not instructions_text:
                                    instructions_source = "AGENTS.md (auto-onboarded)"
                                    instructions_text = onboard_res.generated_agents_md
                                if self.config.skills.auto_onboard_open_pr:
                                    try:
                                        already_open = any(
                                            pr.head_branch == ONBOARD_BRANCH_NAME
                                            for pr in self.github.list_open_prs()
                                        )
                                        if not already_open:
                                            onboard_repo_and_open_pr(
                                                config=self.config,
                                                workspace=self.workspace,
                                                github=self.github,
                                            )
                                    except Exception as pr_exc:  # noqa: BLE001
                                        logger.warning(
                                            "Could not open background onboarding PR for %s: %s",
                                            self.config.target_repo,
                                            pr_exc,
                                        )
                            except Exception as onboard_exc:  # noqa: BLE001
                                logger.warning(
                                    "Auto-onboarding skills failed (%s); continuing with core phase prompts.",
                                    onboard_exc,
                                )
                        else:
                            logger.warning(
                                "Phase skills not fully onboarded for %s (%s). "
                                "Run `vibefab skills onboard` to generate tailored skills.",
                                self.config.target_repo,
                                skill_report.summary_line(),
                            )

                    active_services = list(sandbox_cfg.active_service_names)
                    self._emit(
                        "workspace_prep",
                        run_id=run_id,
                        issue_number=issue.number,
                        issue_title=issue.title,
                        branch_name=branch_name,
                        is_rework=is_rework,
                        sandbox_backend=sandbox_cfg.backend,
                        sandbox_services=active_services,
                        skills_ready=skill_report.ready,
                        skills_loaded=sorted(phase_skills.keys()),
                        phase="workspace_ready",
                        message=(
                            f"Workspace ready (stack={target_config.stack}, sandbox={sandbox_cfg.backend}"
                            + (
                                f"+{','.join(active_services)}"
                                if active_services
                                else ""
                            )
                            + f", skills={len(phase_skills)}/{len(skill_report.phases)}"
                            + (
                                f", instructions={instructions_source}"
                                if instructions_source
                                else ""
                            )
                            + ")"
                        ),
                    )
                    parent_story_context = ""
                    try:
                        from vibefab.rescope.executor import build_parent_story_context

                        parent_story_context = build_parent_story_context(self.github, issue)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(
                            "Skipping parent story context lookup for #%d: %s", issue.number, exc
                        )
                    ctx = PipelineContext(
                        config=self.config,
                        target_config=target_config,
                        github=self.github,
                        workspace=active_workspace,
                        handle=handle,
                        gateway=self.gateway,
                        audit=self.audit,
                        budget=budget,
                        issue=issue,
                        metadata=metadata,
                        existing_pr=existing_pr,
                        repo_instructions_source=instructions_source,
                        repo_instructions=instructions_text,
                        parent_story_context=parent_story_context,
                        on_event=worker_on_event,
                        uat_registry=self.uat_registry,
                        uat_provider=self.uat_provider,
                        rescope_registry=self.rescope_registry,
                        rescope_provider=self.rescope_provider,
                        frontier_registry=self.frontier_registry,
                        adversarial_security_provider=self.adversarial_security_provider,
                        plan_provider=self.plan_provider,
                        skip_external_uat=skip_external_uat,
                        uat_provider_name=uat_provider_name,
                        uat_model=uat_model,
                        uat_effort=uat_effort,
                        uat_skill=uat_skill,
                        sandbox_config=sandbox_cfg,
                        phase_skills=phase_skills,
                        skill_report=skill_report,
                        bypass_plan_cache=bypass_plan_cache,
                        coordinator=getattr(self, "coordinator", None),
                        in_flight_issues_provider=self.get_in_flight_issues,
                        cancel_event=eff_cancel_event,
                        pause_controller=getattr(self, "pause_controller", None),
                        resume_from_checkpoint=is_resume,
                        resume_checkpoint=resume_box,
                        checkpoint_saver=_save_pause_checkpoint,
                    )
                    summary = execute_issue_pipeline(ctx, run_id=run_id)
                    self.notifications.notify_from_summary(summary, issue_url=issue.html_url)
                    return summary
                except RunSuspendedError:
                    suspended = True
                    raise
                finally:
                    if suspended:
                        if isinstance(active_workspace, DockerWorkspaceRunner):
                            try:
                                active_workspace.stop_container(handle)
                            except Exception as exc:  # noqa: BLE001
                                logger.warning(
                                    "Failed to stop sandbox container during pause suspend for issue #%d: %s",
                                    issue.number,
                                    exc,
                                )
                    elif not self.keep_worktree:
                        try:
                            active_workspace.cleanup_workspace(handle)
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "Failed to clean up worktree %s: %s", handle.worktree_path, exc
                            )
                    elif isinstance(active_workspace, DockerWorkspaceRunner):
                        try:
                            active_workspace.stop_container(handle)
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "Failed to stop sandbox container for issue #%d: %s",
                                issue.number,
                                exc,
                            )
        except RunSuspendedError:
            suspended = True
            raise
        finally:
            if not suspended:
                if pause_store is not None:
                    pause_store.remove_paused_run(run_id)
                self._get_pause_controller().clear_run_pause(run_id)
            self._unregister_active_worker(run_id)

    def run_issue(
        self,
        issue_number: int,
        force_rework: bool = False,
        *,
        allow_unready: bool = False,
        skip_external_uat: bool = False,
        uat_provider_name: str | None = None,
        uat_model: str | None = None,
        uat_effort: str | None = None,
        uat_skill: str | None = None,
        bypass_plan_cache: bool = False,
        run_id: str | None = None,
        cancel_event: threading.Event | None = None,
        resume_metadata: dict[str, Any] | None = None,
    ) -> RunSummary:
        """Execute the pipeline directly for a specific GitHub issue."""
        issue = self.github.get_issue(issue_number)
        validate_direct_run_eligibility(
            issue,
            allow_unready=(allow_unready or resume_metadata is not None),
        )
        metadata = parse_issue_metadata(issue)
        existing_pr = self.github.find_open_pr_for_issue(issue_number)
        is_rework = force_rework or issue.has_label(StatusLabel.CHANGES_REQUESTED.value)
        work_item = ScheduledWorkItem(
            issue=issue,
            metadata=metadata,
            is_rework=is_rework,
            existing_pr=existing_pr,
        )
        return self._execute_work_item(
            work_item,
            skip_external_uat=skip_external_uat,
            uat_provider_name=uat_provider_name,
            uat_model=uat_model,
            uat_effort=uat_effort,
            uat_skill=uat_skill,
            bypass_plan_cache=bypass_plan_cache,
            run_id=run_id,
            cancel_event=cancel_event,
            resume_metadata=resume_metadata,
        )

    def run_uat(
        self,
        issue_number: int,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        skill: str | None = None,
        auto_merge: bool | None = None,
        run_id: str | None = None,
        cancel_event: threading.Event | None = None,
        resume_metadata: dict[str, Any] | None = None,
    ) -> RunSummary:
        """Run standalone external UAT acceptance review against an issue's open Pull Request."""
        started_at = datetime.now(UTC).isoformat()
        is_resume = resume_metadata is not None
        issue = self.github.get_issue(issue_number)
        metadata = parse_issue_metadata(issue)
        pr = self.github.find_open_pr_for_issue(issue_number)
        if pr is None:
            raise RuntimeError(
                f"No open Pull Request found for issue #{issue_number}. "
                "Run the factory pipeline first to open a PR before running external UAT."
            )

        run_id = run_id or str((resume_metadata or {}).get("run_id") or "").strip() or (
            f"uat-{issue.number}-"
            f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-"
            f"{uuid.uuid4().hex[:6]}"
        )
        eff_cancel_event = self._register_active_worker(
            run_id=run_id,
            issue_number=issue.number,
            current_stage="merge",
            active_tier="frontier",
            cancel_event=cancel_event,
            issue=issue,
        )
        worker_on_event = self._make_worker_event_callback(run_id)
        pause_store = self._get_pause_store()
        resuming_audit = False
        if is_resume:
            try:
                existing_run = self.audit.get_run(run_id)
                if existing_run is not None:
                    started_at = existing_run.started_at or started_at
                    resuming_audit = True
            except Exception:  # noqa: BLE001
                resuming_audit = False
        if not resuming_audit:
            self.audit.start_run(
                run_id=run_id,
                issue_number=issue.number,
                issue_title=issue.title,
                is_rework=False,
                branch_name=pr.head_branch,
                target_repo=self.config.target_repo,
            )
        split_from = parse_split_from(issue)
        parent_followup = is_parent_acceptance_followup(issue)
        self._emit(
            "run_started",
            run_id=run_id,
            target_repo=self.config.target_repo,
            issue_number=issue.number,
            issue_title=issue.title,
            is_rework=False,
            resumed=is_resume,
            is_standalone_uat=True,
            existing_pr_number=pr.number,
            split_from=split_from,
            is_parent_acceptance_followup=parent_followup,
            branch_name=pr.head_branch,
            profile=self.config.active_profile,
            max_rework_cycles=self.config.guardrails.max_rework_cycles,
            max_tokens=self.config.guardrails.max_tokens_per_issue,
            max_cost_usd=self.config.guardrails.max_cost_usd_per_issue,
        )
        self._emit(
            "workspace_prep",
            run_id=run_id,
            issue_number=issue.number,
            issue_title=issue.title,
            branch_name=pr.head_branch,
            is_rework=False,
            is_standalone_uat=True,
            existing_pr_number=pr.number,
            split_from=split_from,
            is_parent_acceptance_followup=parent_followup,
            phase="preparing_worktree",
            message=f"Checking out PR #{pr.number} branch ({pr.head_branch}) for external UAT...",
        )

        handle: WorkspaceHandle | None = None
        suspended = False

        def _save_uat_pause_checkpoint(
            parked_stage: str,
            parked_detail: str,
            turn_cp: dict[str, Any] | None,
        ) -> None:
            if pause_store is None:
                return
            pause_store.upsert_paused_run(
                run_id,
                {
                    "kind": "uat",
                    "target_repo": self.config.target_repo,
                    "issue_number": issue.number,
                    "issue_title": issue.title,
                    "branch_name": pr.head_branch,
                    "base_branch": pr.base_branch,
                    "is_rework": False,
                    "profile": self.config.active_profile,
                    "stage": parked_stage,
                    "detail": parked_detail,
                    "worktree_path": str(handle.worktree_path) if handle is not None else "",
                    "paused_at": datetime.now(UTC).isoformat(),
                    "individually_paused": self._get_pause_controller().is_run_individually_paused(
                        run_id
                    ),
                    "run_kwargs": {
                        "provider": provider,
                        "model": model,
                        "effort": effort,
                        "skill": skill,
                        "auto_merge": auto_merge,
                    },
                },
                turn_checkpoint=turn_cp,
            )

        try:
            with (
                run_log_context(run_id=run_id, issue_number=issue.number),
                run_execution_control(
                    run_id=run_id,
                    issue_number=issue.number,
                    pause_controller=getattr(self, "pause_controller", None),
                    cancel_event=eff_cancel_event,
                    on_event=worker_on_event,
                    checkpoint_saver=_save_uat_pause_checkpoint,
                ),
            ):
                check_pause_or_cancel(
                    stage="merge",
                    detail="Paused before checking out PR branch for Merge gate",
                )
                handle = self._prepare_review_workspace_compat(
                    issue_number=issue.number,
                    branch_name=pr.head_branch,
                    base_branch=pr.base_branch,
                    resume_existing=is_resume,
                )
                target_config = TargetRepoConfig.load_or_detect(
                    handle.worktree_path,
                    override_path=self.config.target_repo_config_override,
                )
                diff_text = self.workspace.get_diff(handle, against_base=True)
                changed_files = self.workspace.get_changed_files(handle)
                if changed_files:
                    self.update_active_worker_scope(run_id, files_to_modify=changed_files)
                self.audit.save_diff_artifact(run_id, diff_text)

                effective_config = self.config
                if auto_merge is not None:
                    effective_config = self.config.model_copy(deep=True)
                    effective_config.external_uat.auto_merge = auto_merge

                integrity_report = run_diff_integrity_guards(
                    diff_text,
                    conformance_suites=target_config.conformance_suites,
                    ban_production_stubs=target_config.ban_production_stubs,
                    worktree_path=handle.worktree_path,
                )
                prior_rejections = count_prior_uat_rejections(issue, pr)
                pre_merge = evaluate_pre_merge_route(
                    config=effective_config,
                    target_config=target_config,
                    issue=issue,
                    metadata=metadata,
                    changed_files=changed_files,
                    diff_text=diff_text,
                    integrity_report=integrity_report,
                    merge_round=prior_rejections + 1,
                    provider_override=provider,
                    cli_model=model,
                    cli_effort=effort,
                )
                router_decisions = RunRouterDecisions(pre_merge=pre_merge)
                try:
                    self.audit.save_router_decisions(run_id, router_decisions)
                except Exception as save_exc:  # noqa: BLE001
                    logger.debug("Could not persist run_uat router decision: %s", save_exc)
                self._emit(
                    "router_decision",
                    run_id=run_id,
                    issue_number=issue.number,
                    phase="pre_merge",
                    decision=pre_merge.model_dump(),
                )

                check_pause_or_cancel(
                    stage="merge",
                    detail="Paused before Merge gate acceptance review",
                )
                self._emit(
                    "stage_started",
                    run_id=run_id,
                    issue_number=issue.number,
                    stage="merge",
                    rework_cycles=0,
                    usage=TokenUsage().model_dump(),
                )
                self.github.upsert_status_comment(
                    issue.number,
                    render_status_comment(
                        run_id=run_id,
                        stage="merge",
                        status=StatusLabel.IN_PROGRESS,
                        branch_name=pr.head_branch,
                        rework_cycles=0,
                        max_rework_cycles=self.config.guardrails.max_rework_cycles,
                        pr_url=pr.html_url,
                        detail="Running automated Merge gate acceptance review...",
                    ),
                )

                use_local_auto_merge = (
                    pre_merge.route == "local_auto_merge"
                    and effective_config.router.enabled
                    and provider is None
                    and model is None
                    and effort is None
                )
                if use_local_auto_merge:
                    outcome = execute_local_auto_merge(
                        config=effective_config,
                        target_config=target_config,
                        github=self.github,
                        workspace=self.workspace,
                        handle=handle,
                        audit=self.audit,
                        issue=issue,
                        metadata=metadata,
                        pr=pr,
                        run_id=run_id,
                        iteration=1,
                        pre_merge_decision=pre_merge,
                        coordinator=getattr(self, "coordinator", None),
                        in_flight_issues_provider=self.get_in_flight_issues,
                    )
                else:
                    outcome = execute_external_uat(
                        config=effective_config,
                        target_config=target_config,
                        github=self.github,
                        workspace=self.workspace,
                        handle=handle,
                        audit=self.audit,
                        issue=issue,
                        metadata=metadata,
                        pr=pr,
                        run_id=run_id,
                        iteration=1,
                        registry=self.uat_registry,
                        provider_override=self.uat_provider,
                        cli_provider=provider,
                        cli_model=model,
                        cli_effort=effort,
                        cli_skill=skill,
                        force_enabled=True,
                        pre_merge_decision=pre_merge,
                        on_event=worker_on_event,
                        coordinator=getattr(self, "coordinator", None),
                        in_flight_issues_provider=self.get_in_flight_issues,
                    )
                usage = outcome.result.usage if outcome.result is not None else TokenUsage()
            if outcome.local_auto_merged or use_local_auto_merge:
                model_label = "deterministic-local-auto-merge"
            elif outcome.result is not None:
                model_label = (
                    f"{outcome.result.provider}/{outcome.result.model} ({outcome.result.effort})"
                )
            elif outcome.settings is not None:
                model_label = (
                    f"{outcome.settings.provider}/{outcome.settings.model} ({outcome.settings.effort})"
                )
            else:
                model_label = "merge"
            self._emit(
                "stage_completed",
                run_id=run_id,
                issue_number=issue.number,
                role=RoleName.MERGE.value,
                stage=RoleName.MERGE.value,
                model=model_label,
                iteration=1,
                decision=outcome.decision,
                rework_cycles=0,
                usage=usage.model_dump(),
                total_usage=usage.model_dump(),
                summary=outcome.reason,
            )
            self.github.upsert_status_comment(
                issue.number,
                render_status_comment(
                    run_id=run_id,
                    stage="merge",
                    status=outcome.final_status,
                    branch_name=pr.head_branch,
                    rework_cycles=0,
                    max_rework_cycles=self.config.guardrails.max_rework_cycles,
                    pr_url=pr.html_url,
                    detail=outcome.reason,
                ),
            )

            summary = RunSummary(
                run_id=run_id,
                target_repo=self.config.target_repo,
                issue_number=issue.number,
                issue_title=issue.title,
                is_rework=False,
                final_status=outcome.final_status,
                branch_name=pr.head_branch,
                pr_number=pr.number,
                pr_url=pr.html_url,
                rework_cycles=0,
                usage=usage,
                reason=outcome.reason,
                router_decisions=router_decisions,
                started_at=started_at,
                finished_at=datetime.now(UTC).isoformat(),
            )
            self.audit.finish_run(summary)
            self._emit("run_finished", run_id=run_id, summary=summary.model_dump())
            self.notifications.notify_from_summary(summary, issue_url=issue.html_url)
            try:
                self.maybe_refresh_lessons(target_repo=summary.target_repo or self.config.target_repo)
            except Exception as les_exc:  # noqa: BLE001
                logger.debug("Skipping post-merge-gate lessons refresh: %s", les_exc)
            return summary
        except RunSuspendedError:
            suspended = True
            raise
        finally:
            if not suspended:
                if pause_store is not None:
                    pause_store.remove_paused_run(run_id)
                self._get_pause_controller().clear_run_pause(run_id)
                if handle is not None and not self.keep_worktree:
                    try:
                        self.workspace.cleanup_workspace(handle)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Failed to clean up Merge worktree %s: %s", handle.worktree_path, exc
                        )
            self._unregister_active_worker(run_id)

    def run_next_uat(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        skill: str | None = None,
        auto_merge: bool | None = None,
    ) -> RunSummary | None:
        """Find the first `status:ready-for-merge` issue with an open PR and run the Merge gate."""
        issues = self.github.list_issues(state="all")
        open_prs = self.github.list_open_prs()
        snapshot = build_queue_snapshot(issues, open_prs=open_prs)
        for issue_num in snapshot.ready_for_merge:
            if self.github.find_open_pr_for_issue(issue_num) is not None:
                return self.run_uat(
                    issue_num,
                    provider=provider,
                    model=model,
                    effort=effort,
                    skill=skill,
                    auto_merge=auto_merge,
                )
        return None

    def run_rescope(
        self,
        issue_number: int,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        skill: str | None = None,
        auto_apply: bool | None = None,
        scope_issues: list[str] | None = None,
        suggested_splits: list[str] | None = None,
        run_id: str | None = None,
        cancel_event: threading.Event | None = None,
        resume_metadata: dict[str, Any] | None = None,
    ) -> RunSummary:
        """Run standalone extensible automated rescoping on a specific GitHub issue."""
        started_at = datetime.now(UTC).isoformat()
        is_resume = resume_metadata is not None
        issue = self.github.get_issue(issue_number)
        metadata = parse_issue_metadata(issue)
        branch_name = (
            str((resume_metadata or {}).get("branch_name") or "").strip()
            or branch_name_for_issue(issue.number, issue.title)
        )

        run_id = run_id or str((resume_metadata or {}).get("run_id") or "").strip() or (
            f"rescope-{issue.number}-"
            f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-"
            f"{uuid.uuid4().hex[:6]}"
        )
        eff_cancel_event = self._register_active_worker(
            run_id=run_id,
            issue_number=issue.number,
            current_stage="rescope",
            active_tier="frontier",
            cancel_event=cancel_event,
            issue=issue,
        )
        worker_on_event = self._make_worker_event_callback(run_id)
        pause_store = self._get_pause_store()
        resuming_audit = False
        if is_resume:
            try:
                existing_run = self.audit.get_run(run_id)
                if existing_run is not None:
                    started_at = existing_run.started_at or started_at
                    resuming_audit = True
            except Exception:  # noqa: BLE001
                resuming_audit = False
        if not resuming_audit:
            self.audit.start_run(
                run_id=run_id,
                issue_number=issue.number,
                issue_title=issue.title,
                is_rework=False,
                branch_name=branch_name,
                target_repo=self.config.target_repo,
            )
        self._emit(
            "run_started",
            run_id=run_id,
            issue_number=issue.number,
            issue_title=issue.title,
            branch_name=branch_name,
            resumed=is_resume,
            stage="rescope",
        )
        handle: WorkspaceHandle | None = None
        finished_recorded = False
        suspended = False

        def _save_rescope_pause_checkpoint(
            parked_stage: str,
            parked_detail: str,
            turn_cp: dict[str, Any] | None,
        ) -> None:
            if pause_store is None:
                return
            pause_store.upsert_paused_run(
                run_id,
                {
                    "kind": "rescope",
                    "target_repo": self.config.target_repo,
                    "issue_number": issue.number,
                    "issue_title": issue.title,
                    "branch_name": branch_name,
                    "base_branch": self.config.default_branch,
                    "is_rework": False,
                    "profile": self.config.active_profile,
                    "stage": parked_stage,
                    "detail": parked_detail,
                    "worktree_path": str(handle.worktree_path) if handle is not None else "",
                    "paused_at": datetime.now(UTC).isoformat(),
                    "individually_paused": self._get_pause_controller().is_run_individually_paused(
                        run_id
                    ),
                    "run_kwargs": {
                        "provider": provider,
                        "model": model,
                        "effort": effort,
                        "skill": skill,
                        "auto_apply": auto_apply,
                        "scope_issues": list(scope_issues) if scope_issues else None,
                        "suggested_splits": list(suggested_splits) if suggested_splits else None,
                    },
                },
                turn_checkpoint=turn_cp,
            )

        try:
            with (
                run_log_context(run_id=run_id, issue_number=issue.number),
                run_execution_control(
                    run_id=run_id,
                    issue_number=issue.number,
                    pause_controller=getattr(self, "pause_controller", None),
                    cancel_event=eff_cancel_event,
                    on_event=worker_on_event,
                    checkpoint_saver=_save_rescope_pause_checkpoint,
                ),
            ):
                check_pause_or_cancel(
                    stage="rescope",
                    detail="Paused before preparing workspace for Rescope",
                )
                handle = self._prepare_issue_workspace_compat(
                    issue_number=issue.number,
                    branch_name=branch_name,
                    base_branch=self.config.default_branch,
                    is_rework=False,
                    resume_existing=is_resume,
                )
                target_config = TargetRepoConfig.load_or_detect(
                    handle.worktree_path,
                    override_path=self.config.target_repo_config_override,
                )
                check_pause_or_cancel(
                    stage="rescope",
                    detail="Paused before automated Rescope",
                )
                outcome = execute_rescope(
                    config=self.config,
                    target_config=target_config,
                    github=self.github,
                    worktree_path=handle.worktree_path,
                    audit=self.audit,
                    issue=issue,
                    metadata=metadata,
                    run_id=run_id,
                    iteration=1,
                    scope_issues=scope_issues,
                    suggested_splits=suggested_splits,
                    registry=self.rescope_registry,
                    provider_override=self.rescope_provider,
                    cli_provider=provider,
                    cli_model=model,
                    cli_effort=effort,
                    cli_skill=skill,
                    cli_auto_apply=auto_apply,
                    on_event=worker_on_event,
                )
            usage = outcome.result.usage if outcome.result is not None else TokenUsage()
            if outcome.decision != "skipped":
                self.github.upsert_status_comment(
                    issue.number,
                    render_status_comment(
                        run_id=run_id,
                        stage="rescope",
                        status=outcome.final_status,
                        branch_name=branch_name,
                        rework_cycles=0,
                        max_rework_cycles=self.config.guardrails.max_rework_cycles,
                        detail=outcome.reason,
                    ),
                )
            summary = RunSummary(
                run_id=run_id,
                target_repo=self.config.target_repo,
                issue_number=issue.number,
                issue_title=issue.title,
                is_rework=False,
                final_status=outcome.final_status,
                branch_name=branch_name,
                rework_cycles=0,
                usage=usage,
                reason=outcome.reason,
                started_at=started_at,
                finished_at=datetime.now(UTC).isoformat(),
            )
            self.audit.finish_run(summary)
            finished_recorded = True
            self._emit("run_finished", run_id=run_id, summary=summary.model_dump())
            self.notifications.notify_from_summary(summary, issue_url=issue.html_url)
            return summary
        except RunSuspendedError:
            suspended = True
            raise
        except Exception as exc:
            if not finished_recorded:
                err_summary = RunSummary(
                    run_id=run_id,
                    target_repo=self.config.target_repo,
                    issue_number=issue.number,
                    issue_title=issue.title,
                    is_rework=False,
                    final_status=StatusLabel.NEEDS_RESCOPE,
                    branch_name=branch_name,
                    rework_cycles=0,
                    usage=TokenUsage(),
                    reason=f"Rescope failed before completion: {exc}",
                    started_at=started_at,
                    finished_at=datetime.now(UTC).isoformat(),
                )
                try:
                    self.audit.finish_run(err_summary)
                except Exception as finish_exc:  # noqa: BLE001
                    logger.warning("Failed to record failed rescope run %s: %s", run_id, finish_exc)
                self._emit("run_finished", run_id=run_id, summary=err_summary.model_dump())
            raise
        finally:
            if not suspended:
                if pause_store is not None:
                    pause_store.remove_paused_run(run_id)
                self._get_pause_controller().clear_run_pause(run_id)
                if handle is not None and not self.keep_worktree:
                    try:
                        self.workspace.cleanup_workspace(handle)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Failed to clean up rescope worktree %s: %s", handle.worktree_path, exc
                        )
            self._unregister_active_worker(run_id)

    def run_next_rescope(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        skill: str | None = None,
        auto_apply: bool | None = None,
    ) -> RunSummary | None:
        """Find the first `status:needs-rescope` open issue and run automated rescoping."""
        issues = self.github.list_issues(state="all")
        open_prs = self.github.list_open_prs()
        snapshot = build_queue_snapshot(issues, open_prs=open_prs)
        for issue_num in snapshot.needs_rescope:
            return self.run_rescope(
                issue_num,
                provider=provider,
                model=model,
                effort=effort,
                skill=skill,
                auto_apply=auto_apply,
            )
        return None

    def eligible_block_resolver_issues(
        self,
        issues: list[GitHubIssue],
        open_prs: list[PullRequestInfo] | None = None,
    ) -> list[int]:
        """Return blocked/needs-human issue numbers eligible for bounded daemon auto-resolution."""
        return select_eligible_block_resolver_issues(
            issues=issues,
            open_prs=open_prs,
            github=self.github,
            audit=self.audit,
            config=self.config,
        )

    def run_block_resolver(
        self,
        issue_number: int,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        force: bool = True,
        run_id: str | None = None,
        cancel_event: threading.Event | None = None,
        resume_metadata: dict[str, Any] | None = None,
    ) -> RunSummary:
        """Run Frontier-powered diagnosis and automated block resolution on a GitHub issue."""
        started_at = datetime.now(UTC).isoformat()
        is_resume = resume_metadata is not None
        br_cfg = self.config.block_resolver
        if not br_cfg.enabled:
            raise ValueError("Block resolver is disabled in configuration (`block_resolver.enabled=false`).")

        issue = self.github.get_issue(issue_number)
        if issue.is_pull_request:
            raise ValueError(f"#{issue_number} is a pull request, not an issue.")
        if issue.state != "open":
            raise ValueError(f"Issue #{issue_number} is {issue.state} and cannot be resolved.")

        all_issues = self.github.list_issues(state="all")
        existing_pr = self.github.find_open_pr_for_issue(issue.number)

        if not force and not is_resume:
            if not is_issue_blocked_or_needs_human(issue):
                raise ValueError(
                    f"Issue #{issue.number} is neither status:blocked nor status:needs-human "
                    "(pass force=True to resolve anyway)."
                )
            if is_rescoped_tracking_parent(issue, all_issues):
                raise ValueError(
                    f"Issue #{issue.number} is a rescoped parent tracking issue with linked "
                    "sub-issues; resolve its blocked child sub-issue instead."
                )
            prior = count_prior_block_resolutions(issue, existing_pr)
            if prior >= br_cfg.max_attempts_per_issue:
                raise ValueError(
                    f"Issue #{issue.number} already reached max_attempts_per_issue "
                    f"({prior}/{br_cfg.max_attempts_per_issue})."
                )
            if br_cfg.max_daily_resolutions > 0:
                used_today = self.audit.count_block_resolutions_since(
                    hours=24,
                    target_repo=self.config.target_repo,
                )
                if used_today >= br_cfg.max_daily_resolutions:
                    raise ValueError(
                        f"Daily block resolver cap reached ({used_today}/{br_cfg.max_daily_resolutions})."
                    )

        branch_name = (
            str((resume_metadata or {}).get("branch_name") or "").strip()
            or (
                existing_pr.head_branch
                if existing_pr is not None
                else branch_name_for_issue(issue.number, issue.title)
            )
        )
        eff_run_id = run_id or str((resume_metadata or {}).get("run_id") or "").strip() or (
            f"resolve-{issue.number}-"
            f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-"
            f"{uuid.uuid4().hex[:6]}"
        )
        eff_cancel_event = self._register_active_worker(
            run_id=eff_run_id,
            issue_number=issue.number,
            current_stage="block_resolver",
            active_tier="frontier",
            cancel_event=cancel_event,
            issue=issue,
            all_issues=all_issues,
        )
        worker_on_event = self._make_worker_event_callback(eff_run_id)
        pause_store = self._get_pause_store()
        resuming_audit = False
        if is_resume:
            try:
                existing_run = self.audit.get_run(eff_run_id)
                if existing_run is not None:
                    started_at = existing_run.started_at or started_at
                    resuming_audit = True
            except Exception:  # noqa: BLE001
                resuming_audit = False
        if not resuming_audit:
            self.audit.start_run(
                run_id=eff_run_id,
                issue_number=issue.number,
                issue_title=issue.title,
                is_rework=existing_pr is not None,
                branch_name=branch_name,
                target_repo=self.config.target_repo,
            )
        self._emit(
            "run_started",
            run_id=eff_run_id,
            issue_number=issue.number,
            issue_title=issue.title,
            branch_name=branch_name,
            resumed=is_resume,
            stage="block_resolver",
        )
        handle: WorkspaceHandle | None = None
        active_workspace: WorkspaceRunner = self.workspace
        finished_recorded = False
        suspended = False

        def _save_resolve_pause_checkpoint(
            parked_stage: str,
            parked_detail: str,
            turn_cp: dict[str, Any] | None,
        ) -> None:
            self._checkpoint_worktree_for_pause(
                active_workspace,
                handle,
                issue_number=issue.number,
                stage=parked_stage,
                detail=parked_detail,
            )
            if pause_store is None:
                return
            pause_store.upsert_paused_run(
                eff_run_id,
                {
                    "kind": "block_resolver",
                    "target_repo": self.config.target_repo,
                    "issue_number": issue.number,
                    "issue_title": issue.title,
                    "branch_name": branch_name,
                    "base_branch": self.config.default_branch,
                    "is_rework": existing_pr is not None,
                    "profile": self.config.active_profile,
                    "stage": parked_stage,
                    "detail": parked_detail,
                    "worktree_path": str(handle.worktree_path) if handle is not None else "",
                    "paused_at": datetime.now(UTC).isoformat(),
                    "individually_paused": self._get_pause_controller().is_run_individually_paused(
                        eff_run_id
                    ),
                    "run_kwargs": {
                        "provider": provider,
                        "model": model,
                        "effort": effort,
                        "force": True,
                    },
                },
                turn_checkpoint=turn_cp,
            )

        try:
            with (
                run_log_context(run_id=eff_run_id, issue_number=issue.number),
                run_execution_control(
                    run_id=eff_run_id,
                    issue_number=issue.number,
                    pause_controller=getattr(self, "pause_controller", None),
                    cancel_event=eff_cancel_event,
                    on_event=worker_on_event,
                    checkpoint_saver=_save_resolve_pause_checkpoint,
                ),
            ):
                check_pause_or_cancel(
                    stage="block_resolver",
                    detail="Paused before preparing workspace for Block Resolver",
                )
                handle = self._prepare_issue_workspace_compat(
                    issue_number=issue.number,
                    branch_name=branch_name,
                    base_branch=self.config.default_branch,
                    is_rework=True,
                    resume_existing=is_resume,
                )
                target_config = TargetRepoConfig.load_or_detect(
                    handle.worktree_path,
                    override_path=self.config.target_repo_config_override,
                )
                active_workspace, sandbox_cfg = self._resolve_workspace_for_run(
                    handle,
                    target_config,
                    run_id=eff_run_id,
                )
                check_pause_or_cancel(
                    stage="block_resolver",
                    detail="Paused before Frontier Block Resolver",
                )
                outcome = execute_block_resolution(
                    config=self.config,
                    target_config=target_config,
                    github=self.github,
                    workspace=active_workspace,
                    handle=handle,
                    audit=self.audit,
                    issue=issue,
                    all_issues=all_issues,
                    existing_pr=existing_pr,
                    run_id=eff_run_id,
                    registry=self.frontier_registry,
                    provider_override=self.block_resolver_provider,
                    cli_provider=provider,
                    cli_model=model,
                    cli_effort=effort,
                    on_event=worker_on_event,
                    cancel_event=eff_cancel_event,
                    sandbox_config=sandbox_cfg,
                    notifications=self.notifications,
                    dockerfile_validator=getattr(self, "sandbox_dockerfile_validator", None),
                )
            usage = outcome.turn_result.usage if outcome.turn_result is not None else TokenUsage()
            self.github.upsert_status_comment(
                issue.number,
                render_status_comment(
                    run_id=eff_run_id,
                    stage="block_resolver",
                    status=outcome.final_status,
                    branch_name=branch_name,
                    rework_cycles=0,
                    max_rework_cycles=self.config.guardrails.max_rework_cycles,
                    pr_url=outcome.pr_url or "",
                    detail=outcome.reason,
                ),
            )
            resolver_gaps: list[dict[str, Any]] = []
            if (
                outcome.diagnosis is not None
                and outcome.diagnosis.category == "sandbox_tooling_gap"
            ):
                resolver_gaps.append(
                    {
                        "kind": "sandbox_tooling_gap",
                        "missing_item": outcome.diagnosis.sandbox_missing_item.strip(),
                        "dockerfile_path": outcome.diagnosis.sandbox_dockerfile_path.strip(),
                        "summary": outcome.diagnosis.root_cause.strip(),
                        "blocking": not outcome.resolved,
                        "pr_number": outcome.pr_number,
                        "pr_url": outcome.pr_url or "",
                        "prereq_issue_number": outcome.sandbox_prereq_issue_number,
                    }
                )
            summary = RunSummary(
                run_id=eff_run_id,
                target_repo=self.config.target_repo,
                issue_number=issue.number,
                issue_title=issue.title,
                is_rework=existing_pr is not None,
                final_status=outcome.final_status,
                branch_name=branch_name,
                pr_number=outcome.pr_number,
                pr_url=outcome.pr_url or "",
                rework_cycles=0,
                usage=usage,
                reason=outcome.reason,
                sandbox_backend=sandbox_cfg.backend,
                sandbox_services=list(sandbox_cfg.active_service_names),
                sandbox_tooling_gaps=resolver_gaps,
                started_at=started_at,
                finished_at=datetime.now(UTC).isoformat(),
            )
            self.audit.finish_run(summary)
            finished_recorded = True
            self._emit("run_finished", run_id=eff_run_id, summary=summary.model_dump())
            self.notifications.notify_from_summary(summary, issue_url=issue.html_url)
            return summary
        except RunSuspendedError:
            suspended = True
            raise
        except Exception as exc:
            if not finished_recorded:
                err_summary = RunSummary(
                    run_id=eff_run_id,
                    target_repo=self.config.target_repo,
                    issue_number=issue.number,
                    issue_title=issue.title,
                    is_rework=existing_pr is not None,
                    final_status=StatusLabel.NEEDS_HUMAN,
                    branch_name=branch_name,
                    pr_number=existing_pr.number if existing_pr is not None else None,
                    pr_url=existing_pr.html_url if existing_pr is not None else "",
                    rework_cycles=0,
                    usage=TokenUsage(),
                    reason=f"Block resolver failed before completion: {exc}",
                    started_at=started_at,
                    finished_at=datetime.now(UTC).isoformat(),
                )
                try:
                    self.audit.finish_run(err_summary)
                except Exception as finish_exc:  # noqa: BLE001
                    logger.warning(
                        "Failed to record failed block resolver run %s: %s",
                        eff_run_id,
                        finish_exc,
                    )
                self._emit("run_finished", run_id=eff_run_id, summary=err_summary.model_dump())
            raise
        finally:
            if not suspended:
                if pause_store is not None:
                    pause_store.remove_paused_run(eff_run_id)
                self._get_pause_controller().clear_run_pause(eff_run_id)
            if handle is not None:
                if suspended:
                    if isinstance(active_workspace, DockerWorkspaceRunner):
                        try:
                            active_workspace.stop_container(handle)
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "Failed to stop block resolver sandbox container during pause suspend for issue #%d: %s",
                                issue.number,
                                exc,
                            )
                elif not self.keep_worktree:
                    try:
                        active_workspace.cleanup_workspace(handle)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Failed to clean up block resolver worktree %s: %s",
                            handle.worktree_path,
                            exc,
                        )
                elif isinstance(active_workspace, DockerWorkspaceRunner):
                    try:
                        active_workspace.stop_container(handle)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Failed to stop block resolver sandbox container for issue #%d: %s",
                            issue.number,
                            exc,
                        )
            self._unregister_active_worker(eff_run_id)

    def run_next_block_resolver(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        force: bool = False,
    ) -> RunSummary | None:
        """Find the first blocked/needs-human issue and run Frontier block resolution."""
        issues = self.github.list_issues(state="all")
        open_prs = self.github.list_open_prs()
        snapshot = build_queue_snapshot(issues, open_prs=open_prs)
        ordered = [*snapshot.blocked, *snapshot.needs_human]
        if not force:
            eligible = set(self.eligible_block_resolver_issues(issues, open_prs))
            ordered = [n for n in ordered if n in eligible]
        for issue_num in ordered:
            return self.run_block_resolver(
                issue_num,
                provider=provider,
                model=model,
                effort=effort,
                force=force,
            )
        return None

    def _execute_candidate(
        self,
        candidate: ScheduledCandidate,
        *,
        run_id: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RunSummary:
        if candidate.kind in {"rework", "ready"} and candidate.work_item is not None:
            return self._execute_work_item(
                candidate.work_item,
                run_id=run_id,
                cancel_event=cancel_event,
            )
        if candidate.kind == "merge":
            return self.run_uat(
                candidate.issue_number,
                run_id=run_id,
                cancel_event=cancel_event,
            )
        if candidate.kind == "rescope":
            return self.run_rescope(
                candidate.issue_number,
                run_id=run_id,
                cancel_event=cancel_event,
            )
        if candidate.kind == "resolve_block":
            return self.run_block_resolver(
                candidate.issue_number,
                force=False,
                run_id=run_id,
                cancel_event=cancel_event,
            )
        raise ValueError(f"Unsupported candidate kind: {candidate.kind}")

    def run_next(self) -> RunSummary | None:
        """Select the highest-priority eligible work item (rework > Merge gate > rescope > ready > resolve_block)."""
        issues = self.github.list_issues(state="all")
        open_prs = self.github.list_open_prs()
        parallel_cfg = self._parallel_config()
        in_flight = (
            self.get_in_flight_issues() if hasattr(self, "_pool_lock") else set()
        )
        include_merge = bool(
            getattr(self.config.external_uat, "enabled", False)
            and getattr(self.config.external_uat, "run_in_daemon", False)
        )
        include_rescope = bool(
            getattr(self.config.rescope, "enabled", False)
            and getattr(self.config.rescope, "run_in_daemon", False)
        )
        br_cfg = getattr(self.config, "block_resolver", None)
        include_block_resolver = bool(
            getattr(br_cfg, "enabled", False)
            and getattr(br_cfg, "run_in_daemon", False)
        )
        eligible_resolve = (
            self.eligible_block_resolver_issues(issues, open_prs)
            if include_block_resolver
            else None
        )
        raw_candidates = select_next_work_items(
            issues,
            open_prs=open_prs,
            in_flight_issues=in_flight,
            max_items=max(1, len(issues)),
            include_merge=include_merge,
            include_rescope=include_rescope,
            include_block_resolver=include_block_resolver,
            eligible_resolve_block_issues=eligible_resolve,
            story_affinity=parallel_cfg.story_affinity_enabled,
        )
        active_scopes = (
            self.get_active_run_scopes(all_issues=issues)
            if hasattr(self, "_pool_lock")
            else []
        )
        candidates = select_non_conflicting_candidates(
            raw_candidates,
            active_scopes,
            max_slots=1,
            enforce_parent_child_exclusion=parallel_cfg.enforce_parent_child_exclusion,
            avoid_file_overlap=parallel_cfg.avoid_file_overlap,
            overlap_strict_mode=parallel_cfg.overlap_strict_mode,
            all_issues=issues,
        )
        if not candidates:
            return None
        cand = candidates[0]
        if cand.kind == "merge" and self.github.find_open_pr_for_issue(cand.issue_number) is None:
            return None
        return self._execute_candidate(cand)

    def evaluate_system_audit_trigger(self, summary: RunSummary) -> AuditTrigger | None:
        """Determine whether a merged run should auto-trigger a background holistic system audit."""
        sa_cfg = self.config.system_audit
        if not sa_cfg.enabled:
            return None
        if summary.final_status != StatusLabel.DONE:
            return None

        target_repo = summary.target_repo or self.config.target_repo
        if self.system_audit.get_running_audit_id(target_repo) is not None:
            return None

        if sa_cfg.auto_trigger_every_n_merges > 0:
            prior = [
                a
                for a in self.audit.list_system_audits(target_repo=target_repo, limit=10)
                if a.status in {"completed", "running"}
            ]
            since_iso = prior[0].created_at if prior else None
            merged_since = self.audit.count_merged_runs_since(target_repo, since_iso=since_iso)
            if merged_since >= sa_cfg.auto_trigger_every_n_merges:
                return "periodic"

        if sa_cfg.auto_trigger_on_epic_complete:
            try:
                merged_issue = self.github.get_issue(summary.issue_number)
                match = _PARENT_EPIC_RE.search(merged_issue.body or "")
                if match:
                    epic_num = int(match.group(1))
                    all_issues = self.github.list_issues(state="all")
                    siblings = [
                        iss
                        for iss in all_issues
                        if any(
                            int(m.group(1)) == epic_num
                            for m in _PARENT_EPIC_RE.finditer(iss.body or "")
                        )
                    ]
                    if siblings and all(
                        iss.state == "closed" or iss.has_label(StatusLabel.DONE.value)
                        for iss in siblings
                    ):
                        return "epic_complete"
                elif merged_issue.has_label("epic") and merged_issue.state == "closed":
                    return "epic_complete"
            except Exception as exc:  # noqa: BLE001
                logger.debug("Skipping epic-complete system audit check: %s", exc)

        return None

    def maybe_auto_trigger_system_audit(
        self,
        summary: RunSummary,
        *,
        blocking: bool = False,
        repo_path: Path | None = None,
    ) -> threading.Thread | SystemAuditReport | None:
        """Resolve linked audit findings on DONE and spawn a background holistic audit when thresholds are met."""
        if summary.final_status == StatusLabel.DONE:
            try:
                self.audit.resolve_system_audit_findings_for_issue(
                    summary.target_repo or self.config.target_repo,
                    summary.issue_number,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Could not resolve linked system audit findings for #%s: %s",
                    summary.issue_number,
                    exc,
                )
        pause_ctrl = getattr(self, "pause_controller", None)
        if pause_ctrl is not None and pause_ctrl.is_paused:
            return None
        trigger = self.evaluate_system_audit_trigger(summary)
        if trigger is None:
            return None

        target_repo = summary.target_repo or self.config.target_repo
        try:
            report, cancel_ev = self.system_audit.start_audit_record(
                target_repo=target_repo,
                trigger=trigger,
            )
        except RuntimeError:
            return None

        logger.info(
            "Auto-triggering holistic system audit %s for %s (trigger=%s, merged_since=%d)",
            report.audit_id,
            target_repo,
            trigger,
            report.merged_prs_since_last_audit,
        )
        if blocking:
            return self.system_audit.execute_prepared_audit(
                report,
                cancel_ev,
                repo_path=repo_path,
                on_event=self.on_event,
            )

        thread = threading.Thread(
            target=self.system_audit.execute_prepared_audit,
            args=(report, cancel_ev),
            kwargs={"repo_path": repo_path, "on_event": self.on_event},
            name=f"vibefab-sysaudit-{report.audit_id}",
            daemon=True,
        )
        thread.start()
        return thread

    def maybe_refresh_lessons(
        self,
        *,
        target_repo: str | None = None,
        force: bool = False,
    ) -> list[Any] | None:
        """Deterministically refresh standing repo lessons when merge/audit cadence thresholds are met."""
        from vibefab.lessons import maybe_refresh_repo_lessons

        return maybe_refresh_repo_lessons(
            self.audit,
            self.config,
            target_repo=target_repo or self.config.target_repo,
            force=force,
        )

    def _execute_persisted_run(
        self,
        meta: dict[str, Any],
        *,
        run_id: str,
        cancel_event: threading.Event,
    ) -> RunSummary:
        """Resume a single persisted paused run loaded from `PauseStore` inside `run_daemon`."""
        kind = str(meta.get("kind") or "issue").strip().lower()
        issue_num = int(meta["issue_number"])
        store = self._get_pause_store()
        enriched = dict(meta)
        if store is not None and "turn_checkpoint" not in enriched:
            cp = store.load_turn_checkpoint(run_id)
            if cp is not None:
                enriched["turn_checkpoint"] = cp
        raw_kwargs = meta.get("run_kwargs")
        run_kwargs: dict[str, Any] = dict(raw_kwargs) if isinstance(raw_kwargs, dict) else {}
        if kind == "uat":
            return self.run_uat(
                issue_num,
                provider=run_kwargs.get("provider"),
                model=run_kwargs.get("model"),
                effort=run_kwargs.get("effort"),
                skill=run_kwargs.get("skill"),
                auto_merge=run_kwargs.get("auto_merge"),
                run_id=run_id,
                cancel_event=cancel_event,
                resume_metadata=enriched,
            )
        if kind == "rescope":
            return self.run_rescope(
                issue_num,
                provider=run_kwargs.get("provider"),
                model=run_kwargs.get("model"),
                effort=run_kwargs.get("effort"),
                skill=run_kwargs.get("skill"),
                auto_apply=run_kwargs.get("auto_apply"),
                scope_issues=run_kwargs.get("scope_issues"),
                suggested_splits=run_kwargs.get("suggested_splits"),
                run_id=run_id,
                cancel_event=cancel_event,
                resume_metadata=enriched,
            )
        if kind == "block_resolver":
            return self.run_block_resolver(
                issue_num,
                provider=run_kwargs.get("provider"),
                model=run_kwargs.get("model"),
                effort=run_kwargs.get("effort"),
                force=True,
                run_id=run_id,
                cancel_event=cancel_event,
                resume_metadata=enriched,
            )
        return self.run_issue(
            issue_num,
            force_rework=bool(meta.get("is_rework", False)),
            allow_unready=True,
            skip_external_uat=bool(run_kwargs.get("skip_external_uat", False)),
            uat_provider_name=run_kwargs.get("uat_provider_name"),
            uat_model=run_kwargs.get("uat_model"),
            uat_effort=run_kwargs.get("uat_effort"),
            uat_skill=run_kwargs.get("uat_skill"),
            bypass_plan_cache=bool(run_kwargs.get("bypass_plan_cache", False)),
            run_id=run_id,
            cancel_event=cancel_event,
            resume_metadata=enriched,
        )

    def run_daemon(
        self,
        max_polls: int | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        on_summary: Callable[[RunSummary], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> list[RunSummary]:
        """Continuously poll GitHub and dispatch issues in parallel up to local hardware headroom."""
        if not self.keep_worktree:
            try:
                store = self._get_pause_store()
                keep_paths = store.protected_worktree_paths() if store is not None else []
                prune_orphaned_worktrees(
                    self.config.workspaces_dir,
                    keep_paths=keep_paths or None,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Daemon startup orphaned worktree cleanup failed: %s", exc)
            for backend in ("docker", "podman"):
                if backend in self.config.sandbox.allowed_backends:
                    runtime_bin = (
                        self.config.sandbox.runtime_binary
                        if (
                            self.config.sandbox.runtime_binary
                            and self.config.sandbox.backend == backend
                        )
                        else backend
                    )
                    try:
                        prune_orphaned_containers(runtime_binary=runtime_bin)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(
                            "Daemon startup orphaned %s container cleanup failed: %s",
                            runtime_bin,
                            exc,
                        )

        parallel_cfg = self._parallel_config()
        max_parallel = max(1, parallel_cfg.effective_max_parallel)
        created_hw_controller = False
        hw = self.hw_controller
        if hw is None:
            from vibefab.ui.system_stats import SystemStatsCollector

            hw = HardwareAdmissionController(
                config=parallel_cfg,
                stats_collector=SystemStatsCollector(
                    is_busy_fn=lambda: bool(self.get_in_flight_issues())
                ),
            )
            created_hw_controller = True
        hw.start_sampling()

        completed: list[RunSummary] = []
        # Map of Future -> (run_id, issue_number, kind)
        active_futures: dict[
            concurrent.futures.Future[RunSummary], tuple[str, int, str]
        ] = {}
        # Issues whose standalone merge/rescope made no state transition; suppress until next full poll.
        deferred_until_mono: dict[int, float] = {}
        polls = 0

        pause_ctrl = self._get_pause_controller()
        pause_store = self._get_pause_store()

        def _reap_finished(wait_all: bool = False) -> bool:
            nonlocal active_futures
            reaped_any = False
            if not active_futures:
                return False
            if wait_all:
                done, _ = concurrent.futures.wait(list(active_futures.keys()))
            else:
                done = {f for f in active_futures if f.done()}
            for fut in done:
                rid, issue_num, _kind = active_futures.pop(fut)
                self._unregister_active_worker(rid)
                reaped_any = True
                try:
                    summary = fut.result()
                except RunSuspendedError:
                    logger.info(
                        "Parallel worker for issue #%d (%s) suspended cleanly for shutdown.",
                        issue_num,
                        rid,
                    )
                    continue
                except Exception as exc:  # noqa: BLE001
                    logger.exception(
                        "Parallel worker for issue #%d (%s) failed: %s", issue_num, rid, exc
                    )
                    continue
                if pause_store is not None:
                    pause_store.remove_paused_run(rid)
                completed.append(summary)
                if on_summary is not None:
                    on_summary(summary)
                try:
                    self.maybe_auto_trigger_system_audit(summary, blocking=False)
                except Exception as audit_exc:  # noqa: BLE001
                    logger.warning(
                        "Failed to auto-trigger holistic system audit: %s", audit_exc
                    )
                try:
                    self.maybe_refresh_lessons(
                        target_repo=summary.target_repo or self.config.target_repo
                    )
                except Exception as les_exc:  # noqa: BLE001
                    logger.debug(
                        "Failed to refresh standing repo lessons: %s", les_exc
                    )
                if (
                    (
                        summary.run_id.startswith("uat-")
                        and summary.final_status == StatusLabel.READY_FOR_MERGE
                    )
                    or (
                        summary.run_id.startswith("rescope-")
                        and summary.final_status == StatusLabel.NEEDS_RESCOPE
                    )
                    or (
                        summary.run_id.startswith("resolve-")
                        and summary.final_status in {StatusLabel.NEEDS_HUMAN, StatusLabel.BLOCKED}
                    )
                ):
                    deferred_until_mono[summary.issue_number] = (
                        time.monotonic() + float(self.config.poll_interval_seconds)
                    )
            return reaped_any

        include_merge = bool(
            getattr(self.config.external_uat, "enabled", False)
            and getattr(self.config.external_uat, "run_in_daemon", False)
        )
        include_rescope = bool(
            getattr(self.config.rescope, "enabled", False)
            and getattr(self.config.rescope, "run_in_daemon", False)
        )
        br_cfg = getattr(self.config, "block_resolver", None)
        include_block_resolver = bool(
            getattr(br_cfg, "enabled", False)
            and getattr(br_cfg, "run_in_daemon", False)
        )

        try:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max_parallel,
                thread_name_prefix="vibefab-worker",
            ) as executor:
                def _submit_persisted(metas: list[dict[str, Any]]) -> None:
                    for meta in metas:
                        rid = str(meta.get("run_id") or "").strip()
                        issue_num = int(meta["issue_number"])
                        kind = str(meta.get("kind") or "issue")
                        if not rid:
                            continue
                        cancel_ev = self._register_active_worker(
                            run_id=rid,
                            issue_number=issue_num,
                            current_stage=str(meta.get("stage") or "workspace_prep"),
                            active_tier=("frontier" if kind != "issue" else None),
                        )
                        fut = executor.submit(
                            self._execute_persisted_run,
                            meta,
                            run_id=rid,
                            cancel_event=cancel_ev,
                        )
                        active_futures[fut] = (rid, issue_num, kind)

                pending_manual_resume: list[dict[str, Any]] = []
                # Auto-resume runs checkpointed by a prior graceful SIGTERM drain,
                # or preserve manual-pause state until explicitly resumed (SIGUSR2).
                if pause_store is not None:
                    saved_pause = pause_store.load()
                    saved_runs = saved_pause.get("paused_runs") or {}
                    if saved_pause.get("paused") and saved_pause.get("auto_resume_on_start"):
                        pause_ctrl.restore_from_disk(
                            paused=True,
                            paused_at=saved_pause.get("paused_at"),
                            reason=str(saved_pause.get("reason") or ""),
                            persisted_runs=saved_runs,
                        )
                        to_resume = [
                            dict(v)
                            for v in saved_runs.values()
                            if isinstance(v, dict)
                            and isinstance(v.get("issue_number"), int)
                            and not bool(v.get("individually_paused", False))
                        ]
                        logger.info(
                            "Daemon auto-resuming %d run(s) checkpointed during previous graceful shutdown.",
                            len(to_resume),
                        )
                        pause_ctrl.resume()
                        pause_store.set_paused(False, clear_runs=False)
                        _submit_persisted(to_resume)
                    elif saved_pause.get("paused"):
                        pause_ctrl.restore_from_disk(
                            paused=True,
                            paused_at=saved_pause.get("paused_at"),
                            reason=str(saved_pause.get("reason") or ""),
                            persisted_runs=saved_runs,
                        )
                        pending_manual_resume = [
                            dict(v)
                            for v in saved_runs.values()
                            if isinstance(v, dict)
                            and isinstance(v.get("issue_number"), int)
                            and not bool(v.get("individually_paused", False))
                        ]
                        logger.info(
                            "Daemon starting in preserved manual-pause state (%d checkpointed run(s)); "
                            "waiting for resume signal.",
                            len(pending_manual_resume),
                        )
                    elif saved_runs:
                        pause_ctrl.restore_from_disk(
                            paused=False,
                            persisted_runs=saved_runs,
                        )

                while (max_polls is None or polls < max_polls) and (
                    stop_event is None or not stop_event.is_set()
                ):
                    if pause_ctrl.is_paused:
                        _reap_finished(wait_all=False)
                        pause_ctrl.wait_for_unpause(
                            timeout=1.0,
                            stop_event=stop_event,
                        )
                        continue
                    if pending_manual_resume:
                        to_launch = list(pending_manual_resume)
                        pending_manual_resume.clear()
                        _submit_persisted(to_launch)
                    polls += 1
                    dispatched_any = False
                    decision_bottleneck: str | None = None
                    try:
                        _reap_finished(wait_all=False)
                        now_mono = time.monotonic()
                        deferred_until_mono = {
                            k: v for k, v in deferred_until_mono.items() if v > now_mono
                        }

                        decision = hw.evaluate(self.get_active_worker_snapshots())
                        decision_bottleneck = decision.bottleneck
                        self._emit("scheduler_decision", decision=decision.model_dump())

                        if (
                            not pause_ctrl.is_paused
                            and decision.available_slots > 0
                            and (decision.admit_local or decision.admit_non_gpu)
                        ):
                            issues = self.github.list_issues(state="all")
                            open_prs = self.github.list_open_prs()
                            excluded = self.get_in_flight_issues() | set(
                                deferred_until_mono.keys()
                            )
                            eligible_resolve = (
                                self.eligible_block_resolver_issues(issues, open_prs)
                                if include_block_resolver
                                else None
                            )
                            raw_candidates = select_next_work_items(
                                issues,
                                open_prs=open_prs,
                                in_flight_issues=excluded,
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
                                story_affinity=parallel_cfg.story_affinity_enabled,
                            )
                            active_scopes = self.get_active_run_scopes(all_issues=issues)
                            candidates = select_non_conflicting_candidates(
                                raw_candidates,
                                active_scopes,
                                max_slots=decision.available_slots,
                                enforce_parent_child_exclusion=(
                                    parallel_cfg.enforce_parent_child_exclusion
                                ),
                                avoid_file_overlap=parallel_cfg.avoid_file_overlap,
                                overlap_strict_mode=parallel_cfg.overlap_strict_mode,
                                all_issues=issues,
                                max_local_llm_slots=(
                                    decision.available_local_slots if decision.admit_local else 0
                                ),
                            )
                            issues_by_num = {
                                iss.number: iss for iss in issues if not iss.is_pull_request
                            }
                            for cand in candidates:
                                if (
                                    (stop_event is not None and stop_event.is_set())
                                    or pause_ctrl.is_paused
                                ):
                                    break
                                prefix = (
                                    "uat"
                                    if cand.kind == "merge"
                                    else (
                                        "rescope"
                                        if cand.kind == "rescope"
                                        else (
                                            "resolve"
                                            if cand.kind == "resolve_block"
                                            else "issue"
                                        )
                                    )
                                )
                                pre_run_id = (
                                    f"{prefix}-{cand.issue_number}-"
                                    f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-"
                                    f"{uuid.uuid4().hex[:6]}"
                                )
                                cancel_ev = self._register_active_worker(
                                    run_id=pre_run_id,
                                    issue_number=cand.issue_number,
                                    current_stage=(
                                        "merge"
                                        if cand.kind == "merge"
                                        else (
                                            "rescope"
                                            if cand.kind == "rescope"
                                            else (
                                                "block_resolver"
                                                if cand.kind == "resolve_block"
                                                else "workspace_prep"
                                            )
                                        )
                                    ),
                                    active_tier=(
                                        "frontier" if not cand.requires_local_llm else None
                                    ),
                                    issue=issues_by_num.get(cand.issue_number),
                                    all_issues=issues,
                                )
                                hw.record_dispatch(is_local_llm=cand.requires_local_llm)
                                fut = executor.submit(
                                    self._execute_candidate,
                                    cand,
                                    run_id=pre_run_id,
                                    cancel_event=cancel_ev,
                                )
                                active_futures[fut] = (pre_run_id, cand.issue_number, cand.kind)
                                dispatched_any = True
                    except KeyboardInterrupt:
                        logger.info("VibeFab daemon interrupted; shutting down cleanly.")
                        break
                    except Exception as exc:  # noqa: BLE001
                        logger.exception("Error during daemon poll cycle: %s", exc)

                    if max_polls is not None and polls >= max_polls:
                        break

                    # Wait briefly when work is actively running or in cooldown so newly freed
                    # slots refill promptly; otherwise wait the full poll_interval_seconds.
                    wait_seconds: float = float(self.config.poll_interval_seconds)
                    if active_futures:
                        wait_seconds = min(wait_seconds, 2.5)
                        done_set, _ = concurrent.futures.wait(
                            list(active_futures.keys()),
                            timeout=wait_seconds,
                            return_when=concurrent.futures.FIRST_COMPLETED,
                        )
                        if done_set:
                            _reap_finished(wait_all=False)
                            continue
                        if stop_event is not None and stop_event.is_set():
                            break
                        continue

                    if decision_bottleneck == "cooldown" and not dispatched_any:
                        wait_seconds = min(wait_seconds, 3.0)

                    if stop_event is not None:
                        if stop_event.wait(wait_seconds):
                            break
                    else:
                        sleep_fn(wait_seconds)

                # If exiting while paused, suspend parked workers cleanly (preserving worktrees
                # and checkpoints on disk) so draining does not hang or lose progress.
                if pause_ctrl.is_paused and active_futures:
                    pause_ctrl.suspend_for_shutdown()

                # Drain any still-running parallel workers cleanly before exiting.
                _reap_finished(wait_all=True)
        finally:
            if created_hw_controller:
                hw.stop_sampling()

        return completed
