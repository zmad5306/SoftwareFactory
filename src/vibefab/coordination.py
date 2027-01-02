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


class RunSuspendedError(RuntimeError):
    """Raised when a parked paused run unwinds cleanly for server shutdown/restart.

    Unlike `RunCancelledError`, a suspended run preserves its git worktree, GitHub
    `status:in-progress` label, LangGraph SQLite checkpoint, and persisted turn
    checkpoint on disk so it resumes seamlessly after the server restarts.
    """


class ResumeCheckpointBox:
    """One-shot container for a persisted mid-turn or deterministic-check checkpoint."""

    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self._lock = threading.Lock()
        self._payload: dict[str, Any] | None = dict(payload) if payload else None

    @property
    def has_pending(self) -> bool:
        with self._lock:
            return self._payload is not None

    def peek(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._payload) if self._payload is not None else None

    def consume(
        self,
        checkpoint_kind: str,
        *,
        role: str | None = None,
        build_step_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Return and clear the checkpoint if it matches the requested kind/role/step."""
        with self._lock:
            if self._payload is None:
                return None
            if str(self._payload.get("checkpoint_kind") or "") != checkpoint_kind:
                return None
            if role is not None and str(self._payload.get("role") or "") != role:
                return None
            saved_step = str(self._payload.get("build_step_id") or "")
            if build_step_id is not None and saved_step and saved_step != build_step_id:
                return None
            found = dict(self._payload)
            self._payload = None
            return found

    def clear(self) -> None:
        with self._lock:
            self._payload = None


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
    - Active workers finish their current atomic turn/tool/command, durably persist their
      exact checkpoint to disk, then park cleanly inside `wait_if_paused(...)` with their
      full in-memory context, git worktree, sandbox container, and paused wall-clock budget.
    - On clean server shutdown while paused (`suspend_for_shutdown()`), parked workers unwind
      via `RunSuspendedError` while preserving worktrees, GitHub status, LangGraph SQLite
      checkpoints, and persisted turn checkpoints on disk.
    - Resuming wakes every live parked worker and allows callers to relaunch any durably
      persisted runs restored from disk after a restart.
    - Cancelling a single paused run wakes it cleanly without resuming other paused runs.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._paused: bool = False
        self._shutting_down: bool = False
        self._paused_at: str | None = None
        self._paused_mono: float | None = None
        self._reason: str = ""
        self._waiting_runs: dict[str, dict[str, Any]] = {}
        self._persisted_runs: dict[str, dict[str, Any]] = {}
        self._listeners: list[Callable[[], None]] = []

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def is_shutting_down(self) -> bool:
        return self._shutting_down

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

    def restore_from_disk(
        self,
        *,
        paused: bool,
        paused_at: str | None = None,
        reason: str = "",
        persisted_runs: dict[str, dict[str, Any]] | Collection[dict[str, Any]] | None = None,
    ) -> None:
        """Hydrate paused state and durably suspended runs loaded from `PauseStore` on startup."""
        with self._cond:
            self._shutting_down = False
            self._paused = bool(paused)
            self._paused_at = paused_at if paused else None
            self._paused_mono = time.monotonic() if paused else None
            self._reason = (reason or "").strip() if paused else ""
            self._persisted_runs = {}
            if paused and persisted_runs:
                items: list[tuple[str, dict[str, Any]]] = []
                if isinstance(persisted_runs, dict):
                    for key, val in persisted_runs.items():
                        if isinstance(val, dict):
                            items.append((str(val.get("run_id") or key).strip(), val))
                else:
                    for val in persisted_runs:
                        if isinstance(val, dict):
                            items.append((str(val.get("run_id") or "").strip(), val))
                for rid, meta in items:
                    if not rid:
                        continue
                    self._persisted_runs[rid] = {
                        "run_id": rid,
                        "issue_number": meta.get("issue_number"),
                        "stage": str(meta.get("stage") or ""),
                        "detail": str(meta.get("detail") or "Paused (restored after restart)"),
                        "paused_at": str(meta.get("paused_at") or paused_at or ""),
                        "persisted": True,
                    }

    def remove_persisted_run(self, run_id: str) -> None:
        changed = False
        with self._cond:
            if run_id in self._persisted_runs:
                self._persisted_runs.pop(run_id, None)
                changed = True
        if changed:
            self._notify_listeners()

    def clear_persisted_runs(self) -> None:
        with self._cond:
            self._persisted_runs.clear()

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
            if self._paused or self._persisted_runs:
                self._paused = False
                self._paused_at = None
                self._paused_mono = None
                self._reason = ""
                self._persisted_runs.clear()
                self._cond.notify_all()
                changed = True
        if changed:
            self._notify_listeners()
        return changed

    def suspend_for_shutdown(self) -> None:
        """Wake all parked workers with `RunSuspendedError` so shutdown preserves paused state on disk."""
        with self._cond:
            self._shutting_down = True
            self._cond.notify_all()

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
                if self._shutting_down or (stop_event is not None and stop_event.is_set()):
                    return False
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(timeout=min(remaining, 0.25))
                else:
                    self._cond.wait(timeout=0.25)
            return True

    def wait_until_all_parked(
        self,
        active_run_ids_fn: Callable[[], Collection[str]],
        *,
        timeout: float = 60.0,
        abort_event: threading.Event | None = None,
    ) -> bool:
        """Wait until every active run has parked and finished its durable checkpoint callback.

        Returns True when all active runs are safely parked (or no runs remain active), or False
        if `timeout` elapsed or `abort_event` was set first.
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if abort_event is not None and abort_event.is_set():
                return False
            active_ids = [str(rid) for rid in active_run_ids_fn() if rid]
            with self._cond:
                if not active_ids:
                    return True
                all_ready = all(
                    (rid in self._persisted_runs)
                    or (
                        rid in self._waiting_runs
                        and bool(self._waiting_runs[rid].get("checkpoint_ready", False))
                    )
                    for rid in active_ids
                )
                if all_ready:
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=min(remaining, 0.15))

    def snapshot(self, active_run_ids: Collection[str] | None = None) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of global pause state and parked runs."""
        with self._lock:
            paused = self._paused
            paused_at = self._paused_at
            reason = self._reason
            combined_waiting: dict[str, dict[str, Any]] = {
                k: dict(v) for k, v in self._persisted_runs.items()
            }
            for k, v in self._waiting_runs.items():
                combined_waiting[k] = dict(v)

        waiting_list = list(combined_waiting.values())
        paused_run_ids = sorted(combined_waiting.keys())
        if active_run_ids is not None:
            active_set = {str(rid) for rid in active_run_ids if rid} | set(
                combined_waiting.keys()
            )
            active_count = len(active_set)
            parked_active_count = sum(1 for rid in active_set if rid in combined_waiting)
            in_flight_count = max(0, active_count - parked_active_count)
        else:
            active_count = len(combined_waiting)
            parked_active_count = len(combined_waiting)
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
        on_park: Callable[[str, str, str], None] | None = None,
    ) -> bool:
        """Park the calling worker if factory pause is active; always checks cancellation first.

        Returns True if the worker parked and resumed, False if not paused.
        Raises `RunCancelledError` if `cancel_event` is set before or during pause.
        Raises `RunSuspendedError` if `suspend_for_shutdown()` is triggered while parked.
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
                "checkpoint_ready": False,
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
        if on_park is not None:
            with contextlib.suppress(Exception):
                on_park(stage, eff_detail, paused_at_iso)
        with self._cond:
            if wait_key in self._waiting_runs:
                self._waiting_runs[wait_key]["checkpoint_ready"] = True
            self._cond.notify_all()
        self._notify_listeners()

        cancelled = False
        suspended = False
        try:
            with self._cond:
                while self._paused:
                    if self._shutting_down:
                        suspended = True
                        break
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        break
                    self._cond.wait(timeout=0.25)
                if not suspended and self._shutting_down and self._paused:
                    suspended = True
                elif not suspended and cancel_event is not None and cancel_event.is_set():
                    cancelled = True
        finally:
            with self._cond:
                if entered:
                    self._waiting_runs.pop(wait_key, None)
            paused_duration = max(0.0, time.monotonic() - paused_mono)
            if callable(exit_pause):
                exit_pause()
            if not cancelled and not suspended and on_event is not None:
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
            if not suspended:
                self._notify_listeners()

        if suspended:
            raise RunSuspendedError(
                f"Run {run_id or ''} for issue #{issue_number} suspended cleanly for server restart."
                if issue_number is not None
                else f"Run {run_id or ''} suspended cleanly for server restart."
            )
        if cancelled:
            raise RunCancelledError(
                f"Run {run_id or ''} for issue #{issue_number} was cancelled while paused."
                if issue_number is not None
                else f"Run {run_id or ''} was cancelled while paused."
            )
        return True


@dataclass(frozen=True)
class RunExecutionControl:
    """Thread/task-local cooperative pause, checkpoint, and cancel handles for the active worker."""

    run_id: str | None = None
    issue_number: int | None = None
    pause_controller: FactoryPauseController | None = None
    cancel_event: threading.Event | None = None
    budget: Any | None = None
    on_event: Callable[[dict[str, Any]], None] | None = None
    checkpoint_saver: Callable[[str, str, dict[str, Any] | None], None] | None = None
    resume_checkpoint: ResumeCheckpointBox | None = None
    active_build_step_id: str | None = None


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
    checkpoint_saver: Callable[[str, str, dict[str, Any] | None], None] | None = None,
    resume_checkpoint: ResumeCheckpointBox | None = None,
    active_build_step_id: str | None = None,
) -> Iterator[None]:
    """Bind cooperative pause/cancel/checkpoint handles to the current execution context.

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
        checkpoint_saver=(
            checkpoint_saver
            if checkpoint_saver is not None
            else (prev.checkpoint_saver if prev else None)
        ),
        resume_checkpoint=(
            resume_checkpoint
            if resume_checkpoint is not None
            else (prev.resume_checkpoint if prev else None)
        ),
        active_build_step_id=(
            active_build_step_id
            if active_build_step_id is not None
            else (prev.active_build_step_id if prev else None)
        ),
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
    turn_checkpoint_fn: Callable[[], dict[str, Any]] | None = None,
) -> bool:
    """Cooperative pause/cancel checkpoint safe to call at any turn, tool, or stage boundary.

    Returns True if the calling worker parked due to a factory pause and subsequently resumed.
    Raises `RunCancelledError` if cancellation was requested.
    Raises `RunSuspendedError` if the server is shutting down while paused.
    """
    ctrl = get_current_execution_control()
    eff_pause = pause_controller if pause_controller is not None else ctrl.pause_controller
    eff_cancel = cancel_event if cancel_event is not None else ctrl.cancel_event
    eff_run_id = run_id if run_id is not None else ctrl.run_id
    eff_issue = issue_number if issue_number is not None else ctrl.issue_number
    eff_budget = budget if budget is not None else ctrl.budget
    eff_on_event = on_event if on_event is not None else ctrl.on_event
    saver = ctrl.checkpoint_saver

    def _on_park(parked_stage: str, parked_detail: str, _paused_at: str) -> None:
        if saver is None:
            return
        cp_payload: dict[str, Any] | None = None
        if turn_checkpoint_fn is not None:
            with contextlib.suppress(Exception):
                cp_payload = turn_checkpoint_fn()
                if isinstance(cp_payload, dict) and ctrl.active_build_step_id:
                    cp_payload.setdefault("build_step_id", ctrl.active_build_step_id)
        saver(parked_stage, parked_detail, cp_payload)

    if eff_pause is not None:
        return eff_pause.wait_if_paused(
            run_id=eff_run_id,
            issue_number=eff_issue,
            stage=stage,
            detail=detail,
            cancel_event=eff_cancel,
            budget=eff_budget,
            on_event=eff_on_event,
            on_park=_on_park if saver is not None else None,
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
