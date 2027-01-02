"""Concurrency coordination primitives for parallel VibeFab issue execution.

Provides:
- Per-repo locks for shared git base-clone mutations (`git_lock`) and PR merge
  serialization (`merge_lock`).
- Per-(repo, parent_issue) single-flight locks (`parent_accept_lock`) so concurrent
  sibling completions never trigger duplicate Frontier parent acceptance reviews.
- Cooperative run cancellation error (`RunCancelledError`).
- Global cooperative pause/resume barrier (`FactoryPauseController`) so all
  in-progress runs park cleanly at safe turn/step boundaries with zero lost context
  and resume seamlessly later.
- ContextVar-backed run context (`run_log_context` / `get_current_run_context`)
  and execution control (`run_execution_control` / `check_pause_or_cancel`).
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
import time
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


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


class FactoryPauseController:
    """Thread-safe cooperative pause/resume barrier shared across all factory workers.

    When paused:
    - Dispatchers (daemon, webhooks, manual run actions) stop starting new work immediately.
    - Active workers finish their current atomic turn/tool/command, then park cleanly inside
      `wait_if_paused(...)` with their full in-memory context, git worktree, sandbox container,
      and paused wall-clock budget intact.
    - Resuming wakes every parked worker simultaneously at its exact next turn/step.
    - Cancelling a single paused run wakes it cleanly without resuming other paused runs.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._paused: bool = False
        self._paused_at: str | None = None
        self._paused_mono: float | None = None
        self._reason: str = ""
        self._waiting_runs: dict[str, dict[str, Any]] = {}
        self._listeners: list[Callable[[], None]] = []

    @property
    def is_paused(self) -> bool:
        return self._paused

    def add_listener(self, callback: Callable[[], None]) -> None:
        """Register a listener invoked whenever pause state or parked runs change."""
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def _notify_listeners(self) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            with contextlib.suppress(Exception):
                cb()

    def pause(self, reason: str = "") -> bool:
        """Engage factory-wide pause. Returns True if state transitioned to paused."""
        changed = False
        cleaned = (reason or "").strip()
        with self._cond:
            if not self._paused:
                self._paused = True
                self._paused_at = datetime.now(UTC).isoformat()
                self._paused_mono = time.monotonic()
                self._reason = cleaned
                changed = True
            elif cleaned and not self._reason:
                self._reason = cleaned
                changed = True
        if changed:
            self._notify_listeners()
        return changed

    def resume(self) -> bool:
        """Release factory-wide pause and wake all parked workers. Returns True if resumed."""
        changed = False
        with self._cond:
            if self._paused:
                self._paused = False
                self._paused_at = None
                self._paused_mono = None
                self._reason = ""
                self._cond.notify_all()
                changed = True
        if changed:
            self._notify_listeners()
        return changed

    def wake_all(self) -> None:
        """Wake parked workers to re-check cancellation without changing paused state."""
        with self._cond:
            self._cond.notify_all()

    def wait_for_unpause(
        self,
        *,
        timeout: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        """Block a dispatcher loop until resumed, stopped, or `timeout` elapses.

        Returns True if the controller is no longer paused.
        """
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        with self._cond:
            while self._paused:
                if stop_event is not None and stop_event.is_set():
                    return False
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(timeout=min(remaining, 0.25))
                else:
                    self._cond.wait(timeout=0.25)
            return True

    def snapshot(self, active_run_ids: Collection[str] | None = None) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of global pause state and parked runs."""
        with self._lock:
            paused = self._paused
            paused_at = self._paused_at
            reason = self._reason
            waiting_map = {k: dict(v) for k, v in self._waiting_runs.items()}

        waiting_list = list(waiting_map.values())
        paused_run_ids = sorted(waiting_map.keys())
        if active_run_ids is not None:
            active_set = {str(rid) for rid in active_run_ids if rid}
            active_count = len(active_set)
            parked_active_count = sum(1 for rid in active_set if rid in waiting_map)
            in_flight_count = max(0, active_count - parked_active_count)
        else:
            active_count = len(waiting_map)
            parked_active_count = len(waiting_map)
            in_flight_count = 0

        if not paused:
            state = "active"
        elif in_flight_count > 0:
            state = "pausing"
        else:
            state = "paused"

        return {
            "paused": paused,
            "state": state,
            "paused_at": paused_at,
            "reason": reason,
            "paused_run_ids": paused_run_ids,
            "paused_count": parked_active_count,
            "active_count": active_count,
            "in_flight_count": in_flight_count,
            "waiting_runs": waiting_list,
        }

    def wait_if_paused(
        self,
        *,
        run_id: str | None = None,
        issue_number: int | None = None,
        stage: str = "",
        detail: str = "",
        cancel_event: threading.Event | None = None,
        budget: Any | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> bool:
        """Park the calling worker if factory pause is active; always checks cancellation first.

        Returns True if the worker parked and resumed, False if not paused.
        Raises `RunCancelledError` if `cancel_event` is set before or during pause.
        """
        if cancel_event is not None and cancel_event.is_set():
            raise RunCancelledError(
                f"Run {run_id or ''} for issue #{issue_number} was cancelled."
                if issue_number is not None
                else f"Run {run_id or ''} was cancelled."
            )
        if not self._paused:
            return False

        wait_key = (run_id or "").strip() or f"thread-{threading.get_ident()}"
        paused_at_iso = datetime.now(UTC).isoformat()
        paused_mono = time.monotonic()
        eff_detail = (detail or "").strip() or (
            f"Paused at {stage.replace('_', ' ')} — waiting for resume..."
            if stage
            else "Paused — waiting for resume..."
        )
        entered = False
        pause_reason = ""
        with self._cond:
            if cancel_event is not None and cancel_event.is_set():
                raise RunCancelledError(
                    f"Run {run_id or ''} for issue #{issue_number} was cancelled."
                    if issue_number is not None
                    else f"Run {run_id or ''} was cancelled."
                )
            if not self._paused:
                return False
            pause_reason = self._reason
            self._waiting_runs[wait_key] = {
                "run_id": run_id or wait_key,
                "issue_number": issue_number,
                "stage": stage,
                "detail": eff_detail,
                "paused_at": paused_at_iso,
            }
            entered = True

        enter_pause = getattr(budget, "enter_pause", None)
        exit_pause = getattr(budget, "exit_pause", None)
        if callable(enter_pause):
            enter_pause()

        if on_event is not None:
            with contextlib.suppress(Exception):
                on_event(
                    {
                        "type": "run_paused",
                        "timestamp": paused_at_iso,
                        "run_id": run_id,
                        "issue_number": issue_number,
                        "stage": stage,
                        "detail": eff_detail,
                        "reason": pause_reason,
                    }
                )
        self._notify_listeners()

        cancelled = False
        try:
            with self._cond:
                while self._paused:
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        break
                    self._cond.wait(timeout=0.25)
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
        finally:
            with self._cond:
                if entered:
                    self._waiting_runs.pop(wait_key, None)
            paused_duration = max(0.0, time.monotonic() - paused_mono)
            if callable(exit_pause):
                exit_pause()
            if not cancelled and on_event is not None:
                with contextlib.suppress(Exception):
                    on_event(
                        {
                            "type": "run_resumed",
                            "timestamp": datetime.now(UTC).isoformat(),
                            "run_id": run_id,
                            "issue_number": issue_number,
                            "stage": stage,
                            "detail": eff_detail,
                            "paused_seconds": round(paused_duration, 2),
                        }
                    )
            self._notify_listeners()

        if cancelled:
            raise RunCancelledError(
                f"Run {run_id or ''} for issue #{issue_number} was cancelled while paused."
                if issue_number is not None
                else f"Run {run_id or ''} was cancelled while paused."
            )
        return True


@dataclass(frozen=True)
class RunExecutionControl:
    """Thread/task-local cooperative pause and cancel handles for the active worker."""

    run_id: str | None = None
    issue_number: int | None = None
    pause_controller: FactoryPauseController | None = None
    cancel_event: threading.Event | None = None
    budget: Any | None = None
    on_event: Callable[[dict[str, Any]], None] | None = None


_CURRENT_EXECUTION_CONTROL: contextvars.ContextVar[RunExecutionControl | None] = (
    contextvars.ContextVar("vibefab_execution_control", default=None)
)


def get_current_execution_control() -> RunExecutionControl:
    """Return the active cooperative pause/cancel control context for this thread."""
    return _CURRENT_EXECUTION_CONTROL.get() or RunExecutionControl()


@contextlib.contextmanager
def run_execution_control(
    *,
    run_id: str | None = None,
    issue_number: int | None = None,
    pause_controller: FactoryPauseController | None = None,
    cancel_event: threading.Event | None = None,
    budget: Any | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> Iterator[None]:
    """Bind cooperative pause/cancel handles to the current execution context.

    Unspecified (None) fields inherit from any enclosing `run_execution_control` context.
    """
    prev = _CURRENT_EXECUTION_CONTROL.get()
    merged = RunExecutionControl(
        run_id=run_id if run_id is not None else (prev.run_id if prev else None),
        issue_number=(
            issue_number if issue_number is not None else (prev.issue_number if prev else None)
        ),
        pause_controller=(
            pause_controller
            if pause_controller is not None
            else (prev.pause_controller if prev else None)
        ),
        cancel_event=(
            cancel_event if cancel_event is not None else (prev.cancel_event if prev else None)
        ),
        budget=budget if budget is not None else (prev.budget if prev else None),
        on_event=on_event if on_event is not None else (prev.on_event if prev else None),
    )
    token = _CURRENT_EXECUTION_CONTROL.set(merged)
    try:
        yield
    finally:
        _CURRENT_EXECUTION_CONTROL.reset(token)


def check_pause_or_cancel(
    stage: str = "",
    detail: str = "",
    *,
    pause_controller: FactoryPauseController | None = None,
    cancel_event: threading.Event | None = None,
    run_id: str | None = None,
    issue_number: int | None = None,
    budget: Any | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> bool:
    """Cooperative pause/cancel checkpoint safe to call at any turn, tool, or stage boundary.

    Returns True if the calling worker parked due to a factory pause and subsequently resumed.
    Raises `RunCancelledError` if cancellation was requested.
    """
    ctrl = get_current_execution_control()
    eff_pause = pause_controller if pause_controller is not None else ctrl.pause_controller
    eff_cancel = cancel_event if cancel_event is not None else ctrl.cancel_event
    eff_run_id = run_id if run_id is not None else ctrl.run_id
    eff_issue = issue_number if issue_number is not None else ctrl.issue_number
    eff_budget = budget if budget is not None else ctrl.budget
    eff_on_event = on_event if on_event is not None else ctrl.on_event

    if eff_pause is not None:
        return eff_pause.wait_if_paused(
            run_id=eff_run_id,
            issue_number=eff_issue,
            stage=stage,
            detail=detail,
            cancel_event=eff_cancel,
            budget=eff_budget,
            on_event=eff_on_event,
        )
    if eff_cancel is not None and eff_cancel.is_set():
        raise RunCancelledError(
            f"Run {eff_run_id or ''} for issue #{eff_issue} was cancelled."
            if eff_issue is not None
            else f"Run {eff_run_id or ''} was cancelled."
        )
    return False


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
