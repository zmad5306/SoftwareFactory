"""High-level orchestrator coordinating scheduling, workspaces, LangGraph runs, and polling."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from software_factory.audit import AuditStore
from software_factory.config import (
    FactoryConfig,
    TargetRepoConfig,
    load_repo_agent_instructions,
)
from software_factory.github_client import GitHubControlPlane, RestGitHubClient
from software_factory.graph import PipelineContext, execute_issue_pipeline
from software_factory.issue_parser import branch_name_for_issue, parse_issue_metadata
from software_factory.llm import LiteLLMGateway, LLMGateway
from software_factory.models import RunSummary, ScheduledWorkItem, StatusLabel
from software_factory.safety import CostBudgetTracker
from software_factory.scheduler import QueueSnapshot, build_queue_snapshot, select_next_work_item
from software_factory.workspace.base import WorkspaceRunner
from software_factory.workspace.git_worktree import GitWorktreeRunner

logger = logging.getLogger(__name__)


def _default_clone_url(config: FactoryConfig) -> str:
    if config.repo_clone_url:
        return config.repo_clone_url
    return f"https://github.com/{config.target_repo}.git"


class FactoryOrchestrator:
    """Runs single issues, executes the next scheduled item, or polls GitHub continuously."""

    def __init__(
        self,
        config: FactoryConfig,
        github: GitHubControlPlane | None = None,
        workspace: WorkspaceRunner | None = None,
        gateway: LLMGateway | None = None,
        audit: AuditStore | None = None,
        keep_worktree: bool = False,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.config = config
        self.github: GitHubControlPlane = github or RestGitHubClient(repo=config.target_repo)
        self.workspace: WorkspaceRunner = workspace or GitWorktreeRunner(
            clone_url=_default_clone_url(config),
            workspaces_dir=config.workspaces_dir,
            repo_slug=config.target_repo,
        )
        self.gateway: LLMGateway = gateway or LiteLLMGateway()
        self.audit = audit or AuditStore(
            db_path=config.audit_db_path,
            artifacts_dir=config.audit_artifacts_dir,
        )
        self.keep_worktree = keep_worktree
        self.on_event = on_event

    def queue_status(self) -> QueueSnapshot:
        issues = self.github.list_issues(state="all")
        open_prs = self.github.list_open_prs()
        return build_queue_snapshot(issues, open_prs=open_prs)

    def _execute_work_item(self, work_item: ScheduledWorkItem) -> RunSummary:
        # Refresh full issue (including comments) and open PR review comments.
        issue = self.github.get_issue(work_item.issue.number)
        metadata = parse_issue_metadata(issue)
        existing_pr = self.github.find_open_pr_for_issue(issue.number)
        is_rework = work_item.is_rework or issue.has_label(StatusLabel.CHANGES_REQUESTED.value)

        branch_name = (
            existing_pr.head_branch
            if existing_pr is not None
            else branch_name_for_issue(issue.number, issue.title)
        )
        run_id = (
            f"issue-{issue.number}-"
            f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-"
            f"{uuid.uuid4().hex[:6]}"
        )

        if self.on_event is not None:
            self.on_event(
                {
                    "type": "workspace_prep",
                    "timestamp": datetime.now(UTC).isoformat(),
                    "run_id": run_id,
                    "issue_number": issue.number,
                    "issue_title": issue.title,
                    "branch_name": branch_name,
                    "is_rework": is_rework,
                    "profile": self.config.active_profile,
                    "max_rework_cycles": self.config.guardrails.max_rework_cycles,
                    "max_stagnant_cycles": self.config.guardrails.max_stagnant_cycles,
                    "max_wall_time_seconds": self.config.guardrails.max_wall_time_seconds,
                    "max_tokens": self.config.guardrails.max_tokens_per_issue,
                    "max_cost_usd": self.config.guardrails.max_cost_usd_per_issue,
                    "phase": "preparing_worktree",
                    "message": f"Preparing isolated git worktree ({branch_name})...",
                }
            )

        handle = self.workspace.prepare_issue_workspace(
            issue_number=issue.number,
            branch_name=branch_name,
            base_branch=self.config.default_branch,
            is_rework=is_rework,
        )

        try:
            target_config = TargetRepoConfig.load_or_detect(
                handle.worktree_path,
                override_path=self.config.target_repo_config_override,
            )
            instructions_source, instructions_text = load_repo_agent_instructions(
                handle.worktree_path
            )
            if self.on_event is not None:
                self.on_event(
                    {
                        "type": "workspace_prep",
                        "timestamp": datetime.now(UTC).isoformat(),
                        "run_id": run_id,
                        "issue_number": issue.number,
                        "issue_title": issue.title,
                        "branch_name": branch_name,
                        "is_rework": is_rework,
                        "phase": "workspace_ready",
                        "message": (
                            f"Worktree ready (stack={target_config.stack}"
                            + (
                                f", instructions={instructions_source}"
                                if instructions_source
                                else ""
                            )
                            + ")"
                        ),
                    }
                )
            budget = CostBudgetTracker(self.config.guardrails)
            ctx = PipelineContext(
                config=self.config,
                target_config=target_config,
                github=self.github,
                workspace=self.workspace,
                handle=handle,
                gateway=self.gateway,
                audit=self.audit,
                budget=budget,
                issue=issue,
                metadata=metadata,
                existing_pr=existing_pr,
                repo_instructions_source=instructions_source,
                repo_instructions=instructions_text,
                on_event=self.on_event,
            )
            return execute_issue_pipeline(ctx, run_id=run_id)
        finally:
            if not self.keep_worktree:
                self.workspace.cleanup_workspace(handle)

    def run_issue(self, issue_number: int, force_rework: bool = False) -> RunSummary:
        """Execute the 6-role pipeline directly for a specific GitHub issue."""
        issue = self.github.get_issue(issue_number)
        metadata = parse_issue_metadata(issue)
        existing_pr = self.github.find_open_pr_for_issue(issue_number)
        is_rework = force_rework or issue.has_label(StatusLabel.CHANGES_REQUESTED.value)
        work_item = ScheduledWorkItem(
            issue=issue,
            metadata=metadata,
            is_rework=is_rework,
            existing_pr=existing_pr,
        )
        return self._execute_work_item(work_item)

    def run_next(self) -> RunSummary | None:
        """Select the highest-priority eligible issue from GitHub and run it."""
        issues = self.github.list_issues(state="all")
        open_prs = self.github.list_open_prs()
        work_item = select_next_work_item(issues, open_prs=open_prs)
        if work_item is None:
            return None
        return self._execute_work_item(work_item)

    def run_daemon(
        self,
        max_polls: int | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        on_summary: Callable[[RunSummary], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> list[RunSummary]:
        """Continuously poll GitHub for eligible work one issue at a time."""
        completed: list[RunSummary] = []
        polls = 0
        while (max_polls is None or polls < max_polls) and (
            stop_event is None or not stop_event.is_set()
        ):
            polls += 1
            try:
                summary = self.run_next()
                if summary is not None:
                    completed.append(summary)
                    if on_summary is not None:
                        on_summary(summary)
                    continue
            except KeyboardInterrupt:
                logger.info("SoftwareFactory daemon interrupted; shutting down cleanly.")
                break
            except Exception as exc:  # noqa: BLE001
                logger.exception("Error during daemon poll cycle: %s", exc)

            if max_polls is not None and polls >= max_polls:
                break
            if stop_event is not None:
                if stop_event.wait(self.config.poll_interval_seconds):
                    break
            else:
                sleep_fn(self.config.poll_interval_seconds)

        return completed
