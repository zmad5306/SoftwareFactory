"""Abstract WorkspaceRunner protocol so v1 git worktrees can upgrade to Docker in v2."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from vibefab.models import CommandEvidence, MergeConflictInfo

# Commit subject prefix used when checkpointing uncommitted work before escalation.
# `prune_orphaned_worktrees` skips deleting local `factory/*` branches carrying this
# checkpoint prefix by default so service restarts/daemon GC do not discard recoverable WIP.
WIP_CHECKPOINT_COMMIT_PREFIX = "wip: checkpoint before escalation"


@dataclass
class WorkspaceHandle:
    """Active isolated workspace prepared for a single GitHub issue."""

    issue_number: int
    worktree_path: Path
    branch_name: str
    base_branch: str
    is_rework: bool = False
    conflict_info: MergeConflictInfo | None = None
    preserve_branch: bool = False
    sandbox_backend: str = "worktree"
    sandbox_services: list[str] = field(default_factory=list)
    sandbox_network: str | None = None
    service_container_ids: list[str] = field(default_factory=list)
    container_id: str | None = None
    container_name: str | None = None
    sandbox_image: str = ""


class WorkspaceRunner(Protocol):
    """Execution environment abstraction for target-repository operations."""

    def prepare_issue_workspace(
        self,
        issue_number: int,
        branch_name: str,
        base_branch: str = "main",
        is_rework: bool = False,
    ) -> WorkspaceHandle: ...

    def prepare_review_workspace(
        self,
        issue_number: int,
        branch_name: str,
        base_branch: str = "main",
    ) -> WorkspaceHandle: ...

    def run_command(
        self,
        handle: WorkspaceHandle,
        command: str,
        name: str = "shell",
        timeout_seconds: int = 120,
    ) -> CommandEvidence: ...

    def get_diff(self, handle: WorkspaceHandle, against_base: bool = True) -> str: ...

    def get_changed_files(self, handle: WorkspaceHandle) -> list[str]: ...

    def get_status(self, handle: WorkspaceHandle) -> str: ...

    def get_recent_commits(self, handle: WorkspaceHandle, limit: int = 10) -> str: ...

    def find_unresolved_conflicts(self, handle: WorkspaceHandle) -> list[str]: ...

    def commit_all(self, handle: WorkspaceHandle, message: str) -> bool: ...

    def push_branch(
        self,
        handle: WorkspaceHandle,
        *,
        force_with_lease: bool = False,
    ) -> None: ...

    def cleanup_workspace(self, handle: WorkspaceHandle) -> None: ...
