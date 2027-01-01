"""Concurrency coordination primitives for parallel VibeFab issue execution.

Provides:
- Per-repo locks for shared git base-clone mutations (`git_lock`) and PR merge
  serialization (`merge_lock`).
- Per-(repo, parent_issue) single-flight locks (`parent_accept_lock`) so concurrent
  sibling completions never trigger duplicate Frontier parent acceptance reviews.
- Cooperative run cancellation error (`RunCancelledError`).
- ContextVar-backed run context (`run_log_context` / `get_current_run_context`)
  so log entries emitted from worker threads automatically carry `run_id` and
  `issue_number` for per-run UI filtering and Summary `#issue` prefixes.
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
from collections.abc import Iterator
from dataclasses import dataclass


class RunCancelledError(RuntimeError):
    """Raised when an active issue run is cooperatively cancelled."""


@dataclass(frozen=True)
class ActiveRunContext:
    """Thread/task-local identity for the currently executing run."""

    run_id: str | None = None
    issue_number: int | None = None


_CURRENT_RUN_CONTEXT: contextvars.ContextVar[ActiveRunContext | None] = contextvars.ContextVar(
    "vibefab_active_run_context",
    default=None,
)


def get_current_run_context() -> ActiveRunContext:
    """Return the active run context (`run_id`, `issue_number`) for the current worker."""
    return _CURRENT_RUN_CONTEXT.get() or ActiveRunContext()


@contextlib.contextmanager
def run_log_context(
    *,
    run_id: str | None = None,
    issue_number: int | None = None,
) -> Iterator[None]:
    """Bind `run_id` and `issue_number` to the current execution context."""
    token = _CURRENT_RUN_CONTEXT.set(ActiveRunContext(run_id=run_id, issue_number=issue_number))
    try:
        yield
    finally:
        _CURRENT_RUN_CONTEXT.reset(token)


class RepoCoordinator:
    """Process-scoped lock registry coordinating parallel workers across repositories."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._git_locks: dict[str, threading.RLock] = {}
        self._merge_locks: dict[str, threading.RLock] = {}
        self._parent_locks: dict[tuple[str, int], threading.RLock] = {}

    @staticmethod
    def _normalize_key(repo_key: str) -> str:
        return repo_key.strip().lower() or "default"

    def git_lock(self, repo_key: str) -> threading.RLock:
        """Return the reentrant lock guarding shared base-clone git operations for `repo_key`."""
        key = self._normalize_key(repo_key)
        with self._guard:
            lock = self._git_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._git_locks[key] = lock
            return lock

    def merge_lock(self, repo_key: str) -> threading.RLock:
        """Return the reentrant lock serializing PR merges and main-drift checks for `repo_key`."""
        key = self._normalize_key(repo_key)
        with self._guard:
            lock = self._merge_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._merge_locks[key] = lock
            return lock

    def parent_accept_lock(self, repo_key: str, parent_issue_number: int) -> threading.RLock:
        """Return the single-flight lock guarding parent story completion for `(repo, parent)`."""
        key = (self._normalize_key(repo_key), int(parent_issue_number))
        with self._guard:
            lock = self._parent_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._parent_locks[key] = lock
            return lock


_DEFAULT_COORDINATOR = RepoCoordinator()


def default_coordinator() -> RepoCoordinator:
    """Return the shared process-wide `RepoCoordinator` instance."""
    return _DEFAULT_COORDINATOR
