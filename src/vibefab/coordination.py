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
import re
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from vibefab.models import GitHubIssue, ParsedIssueMetadata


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
        self._paused_runs: dict[str, dict[str, Any]] = {}
        self._waiting_runs: dict[str, dict[str, Any]] = {}
        self._persisted_runs: dict[str, dict[str, Any]] = {}
        self._listeners: list[Callable[[], None]] = []

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def has_individually_paused_runs(self) -> bool:
        with self._lock:
            return bool(self._paused_runs)

    @property
    def is_shutting_down(self) -> bool:
        return self._shutting_down

    def _is_paused_for_unlocked(self, run_id: str | None) -> bool:
        if self._paused:
            return True
        rid = (run_id or "").strip()
        return bool(rid and rid in self._paused_runs)

    def is_run_paused(self, run_id: str | None) -> bool:
        """Return True if `run_id` should pause (either factory-wide or individually)."""
        with self._lock:
            return self._is_paused_for_unlocked(run_id)

    def is_run_individually_paused(self, run_id: str | None) -> bool:
        """Return True if `run_id` has an explicit per-run pause active."""
        rid = (run_id or "").strip()
        if not rid:
            return False
        with self._lock:
            return rid in self._paused_runs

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
            self._paused_runs = {}
            self._persisted_runs = {}
            if persisted_runs:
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
                    individually_paused = bool(meta.get("individually_paused", False))
                    if not paused and not individually_paused:
                        continue
                    entry_paused_at = str(meta.get("paused_at") or paused_at or "")
                    entry_reason = str(meta.get("paused_reason") or meta.get("reason") or "")
                    if individually_paused:
                        self._paused_runs[rid] = {
                            "run_id": rid,
                            "paused_at": entry_paused_at or datetime.now(UTC).isoformat(),
                            "reason": entry_reason,
                        }
                    self._persisted_runs[rid] = {
                        "run_id": rid,
                        "issue_number": meta.get("issue_number"),
                        "stage": str(meta.get("stage") or ""),
                        "detail": str(meta.get("detail") or "Paused (restored after restart)"),
                        "paused_at": entry_paused_at,
                        "persisted": True,
                        "individually_paused": individually_paused,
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

    def pause_run(self, run_id: str, reason: str = "") -> bool:
        """Engage cooperative pause for a single run. Returns True if state changed."""
        rid = (run_id or "").strip()
        if not rid:
            return False
        changed = False
        cleaned = (reason or "").strip()
        with self._cond:
            existing = self._paused_runs.get(rid)
            if existing is None:
                self._paused_runs[rid] = {
                    "run_id": rid,
                    "paused_at": datetime.now(UTC).isoformat(),
                    "reason": cleaned,
                }
                changed = True
            elif cleaned and not existing.get("reason"):
                existing["reason"] = cleaned
                changed = True
            if rid in self._waiting_runs:
                self._waiting_runs[rid]["individually_paused"] = True
            if rid in self._persisted_runs:
                self._persisted_runs[rid]["individually_paused"] = True
        if changed:
            self._notify_listeners()
        return changed

    def resume_run(self, run_id: str) -> bool:
        """Release individual pause for `run_id` and wake it if factory-wide pause is not active."""
        rid = (run_id or "").strip()
        if not rid:
            return False
        changed = False
        with self._cond:
            if rid in self._paused_runs:
                self._paused_runs.pop(rid, None)
                changed = True
            if not self._paused and rid in self._persisted_runs:
                self._persisted_runs.pop(rid, None)
                changed = True
            if rid in self._waiting_runs:
                self._waiting_runs[rid]["individually_paused"] = False
            if changed:
                self._cond.notify_all()
        if changed:
            self._notify_listeners()
        return changed

    def clear_run_pause(self, run_id: str) -> None:
        """Remove any per-run pause or persisted record once a run finishes or is cancelled."""
        rid = (run_id or "").strip()
        if not rid:
            return
        changed = False
        with self._cond:
            if rid in self._paused_runs:
                self._paused_runs.pop(rid, None)
                changed = True
            if rid in self._persisted_runs:
                self._persisted_runs.pop(rid, None)
                changed = True
            if changed:
                self._cond.notify_all()
        if changed:
            self._notify_listeners()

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

    def resume(self, *, clear_individual: bool = False) -> bool:
        """Release factory-wide pause and wake non-individually-paused parked workers.

        Returns True if state transitioned. Individually paused runs stay cleanly parked
        unless `clear_individual=True`.
        """
        changed = False
        with self._cond:
            if clear_individual and self._paused_runs:
                self._paused_runs.clear()
                changed = True
            non_individual_persisted = [
                rid for rid in self._persisted_runs if rid not in self._paused_runs
            ]
            if self._paused or non_individual_persisted:
                self._paused = False
                self._paused_at = None
                self._paused_mono = None
                self._reason = ""
                for rid in non_individual_persisted:
                    self._persisted_runs.pop(rid, None)
                self._cond.notify_all()
                changed = True
            elif changed:
                self._cond.notify_all()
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
        """Return a JSON-serializable snapshot of global and per-run pause state."""
        with self._lock:
            paused = self._paused
            paused_at = self._paused_at
            reason = self._reason
            paused_runs_copy = {k: dict(v) for k, v in self._paused_runs.items()}
            combined_waiting: dict[str, dict[str, Any]] = {
                k: dict(v) for k, v in self._persisted_runs.items()
            }
            for k, v in self._waiting_runs.items():
                combined_waiting[k] = dict(v)

        waiting_list = list(combined_waiting.values())
        paused_run_ids = sorted(combined_waiting.keys())
        run_pause_requested_ids = sorted(paused_runs_copy.keys())
        if active_run_ids is not None:
            active_set = {str(rid) for rid in active_run_ids if rid} | set(
                combined_waiting.keys()
            )
            active_count = len(active_set)
            parked_active_count = sum(1 for rid in active_set if rid in combined_waiting)
            in_flight_count = max(0, active_count - parked_active_count)
            pausing_run_ids = sorted(
                rid
                for rid in active_set
                if (paused or rid in paused_runs_copy) and rid not in combined_waiting
            )
        else:
            active_count = len(combined_waiting)
            parked_active_count = len(combined_waiting)
            in_flight_count = 0
            pausing_run_ids = sorted(
                rid for rid in paused_runs_copy if rid not in combined_waiting
            )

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
            "run_pause_requested_ids": run_pause_requested_ids,
            "pausing_run_ids": pausing_run_ids,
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
        """Park the calling worker if factory pause or per-run pause is active; always checks cancellation first.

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
        wait_key = (run_id or "").strip() or f"thread-{threading.get_ident()}"
        with self._cond:
            if not self._is_paused_for_unlocked(wait_key):
                return False

        paused_at_iso = datetime.now(UTC).isoformat()
        paused_mono = time.monotonic()
        eff_detail = (detail or "").strip() or (
            f"Paused at {stage.replace('_', ' ')} — waiting for resume..."
            if stage
            else "Paused — waiting for resume..."
        )
        entered = False
        pause_reason = ""
        individually_paused = False
        with self._cond:
            if cancel_event is not None and cancel_event.is_set():
                raise RunCancelledError(
                    f"Run {run_id or ''} for issue #{issue_number} was cancelled."
                    if issue_number is not None
                    else f"Run {run_id or ''} was cancelled."
                )
            if not self._is_paused_for_unlocked(wait_key):
                return False
            per_run_meta = self._paused_runs.get(wait_key)
            individually_paused = per_run_meta is not None
            pause_reason = (
                str(per_run_meta.get("reason") or "") if per_run_meta is not None else ""
            ) or self._reason
            self._waiting_runs[wait_key] = {
                "run_id": run_id or wait_key,
                "issue_number": issue_number,
                "stage": stage,
                "detail": eff_detail,
                "paused_at": paused_at_iso,
                "checkpoint_ready": False,
                "individually_paused": individually_paused,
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
                        "individually_paused": individually_paused,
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
                while self._is_paused_for_unlocked(wait_key):
                    if self._shutting_down:
                        suspended = True
                        break
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        break
                    self._cond.wait(timeout=0.25)
                if not suspended and self._shutting_down and self._is_paused_for_unlocked(wait_key):
                    suspended = True
                elif not suspended and cancel_event is not None and cancel_event.is_set():
                    cancelled = True
        finally:
            with self._cond:
                if entered:
                    self._waiting_runs.pop(wait_key, None)
                if cancelled:
                    self._paused_runs.pop(wait_key, None)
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


_SPLIT_FROM_BODY_RE = re.compile(
    r"(?im)^[\t >*-]*(?:split[ _-]?from|parent[ _-]?story|parent[ _-]?issue|parent)\s*:\s*#?(\d+)\b"
)
_SPLIT_FROM_QUOTE_RE = re.compile(r"(?im)^\s*>\s*split\s+from\s+#?(\d+)\b")
_PARENT_EPIC_BODY_RE = re.compile(r"(?im)parent\s+epic\s*:\s*#?(\d+)\b")
_SUB_ISSUES_MARKER_RE = re.compile(
    r"<!--\s*vibefab-sub-issues\s*:\s*\[([^\]]*)\]\s*-->",
    re.IGNORECASE,
)


def _parse_positive_issue_int(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        match = re.search(r"#?(\d+)", raw.strip())
        if match:
            val = int(match.group(1))
            return val if val > 0 else None
    return None


def _parse_issue_int_collection(raw: Any) -> set[int]:
    found: set[int] = set()
    if raw is None:
        return found
    if isinstance(raw, (int, str)):
        if isinstance(raw, str):
            for tok in re.findall(r"\d+", raw):
                val = int(tok)
                if val > 0:
                    found.add(val)
        else:
            val_opt = _parse_positive_issue_int(raw)
            if val_opt is not None:
                found.add(val_opt)
        return found
    if isinstance(raw, Collection) and not isinstance(raw, (bytes, bytearray)):
        for item in raw:
            if isinstance(item, Mapping):
                val_opt = _parse_positive_issue_int(item.get("number"))
            elif hasattr(item, "number"):
                val_opt = _parse_positive_issue_int(getattr(item, "number", None))
            else:
                val_opt = _parse_positive_issue_int(item)
            if val_opt is not None:
                found.add(val_opt)
    return found


def _normalize_scope_paths(paths: Collection[str] | None) -> frozenset[str]:
    from vibefab.routing import _normalize_rel_path

    if not paths:
        return frozenset()
    normalized: set[str] = set()
    for raw in paths:
        if not isinstance(raw, str):
            continue
        norm = _normalize_rel_path(raw)
        if norm:
            normalized.add(norm)
    return frozenset(normalized)


def _compute_scope_subsystems(
    path_hints: Collection[str],
    explicit_subsystems: Collection[str] = (),
) -> frozenset[str]:
    from vibefab.router import extract_subsystems

    derived = set(extract_subsystems(sorted(path_hints))) if path_hints else set()
    for item in explicit_subsystems:
        cleaned = str(item).strip()
        if cleaned:
            derived.add(cleaned)
    return frozenset(derived)


@dataclass(frozen=True)
class ActiveRunScope:
    """Deterministic scope & parent/child lineage tracked for an active worker or candidate."""

    issue_number: int
    parent_number: int | None = None
    child_numbers: frozenset[int] = field(default_factory=frozenset)
    path_hints: frozenset[str] = field(default_factory=frozenset)
    subsystems: frozenset[str] = field(default_factory=frozenset)
    ancestor_numbers: frozenset[int] = field(default_factory=frozenset)
    descendant_numbers: frozenset[int] = field(default_factory=frozenset)

    def to_worker_fields(self) -> dict[str, Any]:
        """Serialize scope fields stored on `_active_workers[run_id]`."""
        return {
            "issue_number": self.issue_number,
            "parent_number": self.parent_number,
            "child_numbers": sorted(self.child_numbers),
            "path_hints": sorted(self.path_hints),
            "subsystems": sorted(self.subsystems),
        }


def extract_issue_lineage_links(
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata | None = None,
) -> tuple[int | None, set[int], set[int]]:
    """Extract `(parent_number, extra_ancestors, direct_children)` deterministically from an issue.

    Inspects `parse_issue_metadata()` (`split_from`, parent linkage, `parent_epic`, sub-issue
    metadata), body/comment `<!-- vibefab-sub-issues: [...] -->` markers, and any native GitHub
    sub-issue fields attached to `issue`.
    """
    from vibefab.issue_parser import parse_issue_metadata

    meta = metadata or parse_issue_metadata(issue)
    extra = meta.extra
    body = issue.body or ""

    parent_number: int | None = None
    extra_ancestors: set[int] = set()
    direct_children: set[int] = set()

    for key in ("split_from", "parent_story", "parent_issue", "parent"):
        candidate_parent = _parse_positive_issue_int(extra.get(key))
        if candidate_parent is not None and candidate_parent != issue.number:
            if parent_number is None:
                parent_number = candidate_parent
            else:
                extra_ancestors.add(candidate_parent)

    for attr in ("parent_issue_number", "parent_number"):
        attr_parent = _parse_positive_issue_int(getattr(issue, attr, None))
        if attr_parent is not None and attr_parent != issue.number:
            if parent_number is None:
                parent_number = attr_parent
            else:
                extra_ancestors.add(attr_parent)

    if parent_number is None:
        for pattern in (_SPLIT_FROM_QUOTE_RE, _SPLIT_FROM_BODY_RE):
            match = pattern.search(body)
            if match:
                parsed = int(match.group(1))
                if parsed > 0 and parsed != issue.number:
                    parent_number = parsed
                    break

    parent_epic = _parse_positive_issue_int(extra.get("parent_epic"))
    if parent_epic is None:
        epic_match = _PARENT_EPIC_BODY_RE.search(body)
        if epic_match:
            parsed_epic = int(epic_match.group(1))
            if parsed_epic > 0:
                parent_epic = parsed_epic
    if parent_epic is not None and parent_epic != issue.number:
        if parent_number is None:
            parent_number = parent_epic
        elif parent_epic != parent_number:
            extra_ancestors.add(parent_epic)

    for key in ("sub_issues", "child_issues", "children", "child_numbers"):
        direct_children.update(_parse_issue_int_collection(extra.get(key)))

    for attr in ("sub_issues", "child_numbers"):
        direct_children.update(_parse_issue_int_collection(getattr(issue, attr, None)))

    for match in _SUB_ISSUES_MARKER_RE.finditer(body):
        for tok in re.findall(r"\d+", match.group(1)):
            num = int(tok)
            if num > 0:
                direct_children.add(num)

    for comment in issue.comments:
        for match in _SUB_ISSUES_MARKER_RE.finditer(comment.body or ""):
            for tok in re.findall(r"\d+", match.group(1)):
                num = int(tok)
                if num > 0:
                    direct_children.add(num)

    direct_children.discard(issue.number)
    extra_ancestors.discard(issue.number)
    if parent_number is not None:
        extra_ancestors.discard(parent_number)
    return parent_number, extra_ancestors, direct_children


def collect_reachable_nodes(start: int, adjacency: Mapping[int, set[int]]) -> set[int]:
    """Cycle-safe BFS returning all nodes reachable from `start` (excluding `start`)."""
    visited: set[int] = set()
    stack = list(adjacency.get(start, ()))
    while stack:
        node = stack.pop()
        if node == start or node in visited:
            continue
        visited.add(node)
        stack.extend(adjacency.get(node, ()))
    return visited


def build_lineage_graph(
    all_issues: Sequence[GitHubIssue] | None = None,
    scopes: Sequence[ActiveRunScope] = (),
) -> tuple[dict[int, set[int]], dict[int, set[int]]]:
    """Build `(parents_of, children_of)` directed parent->child graphs across board issues and scopes."""
    parents_of: dict[int, set[int]] = {}
    children_of: dict[int, set[int]] = {}

    def _add_edge(parent_num: int, child_num: int) -> None:
        if parent_num <= 0 or child_num <= 0 or parent_num == child_num:
            return
        children_of.setdefault(parent_num, set()).add(child_num)
        parents_of.setdefault(child_num, set()).add(parent_num)

    for issue in all_issues or ():
        if issue.is_pull_request:
            continue
        parent_num, extra_ancestors, direct_children = extract_issue_lineage_links(issue)
        if parent_num is not None:
            _add_edge(parent_num, issue.number)
        for anc in extra_ancestors:
            _add_edge(anc, issue.number)
        for child in direct_children:
            _add_edge(issue.number, child)

    for scope in scopes:
        if scope.parent_number is not None:
            _add_edge(scope.parent_number, scope.issue_number)
        for anc in scope.ancestor_numbers:
            _add_edge(anc, scope.issue_number)
        for child in scope.child_numbers:
            _add_edge(scope.issue_number, child)
        for desc in scope.descendant_numbers:
            _add_edge(scope.issue_number, desc)

    return parents_of, children_of


def build_issue_scope(
    issue: GitHubIssue,
    *,
    all_issues: Sequence[GitHubIssue] | None = None,
    extra_files: Collection[str] = (),
    metadata: ParsedIssueMetadata | None = None,
) -> ActiveRunScope:
    """Deterministically build an `ActiveRunScope` for `issue` using 0-token router & parser helpers."""
    from vibefab.issue_parser import parse_issue_metadata
    from vibefab.router import extract_path_hints

    meta = metadata or parse_issue_metadata(issue)
    corpus = f"{issue.title or ''}\n{issue.body or ''}"
    raw_paths: list[str] = list(extract_path_hints(corpus))
    for key in ("files_to_modify", "path_hints", "files"):
        raw_val = meta.extra.get(key)
        if isinstance(raw_val, str):
            raw_paths.extend(extract_path_hints(raw_val))
        elif isinstance(raw_val, list):
            for entry in raw_val:
                if isinstance(entry, str) and entry.strip():
                    raw_paths.append(entry)
    raw_paths.extend(extra_files)
    path_hints = _normalize_scope_paths(raw_paths)
    subsystems = _compute_scope_subsystems(path_hints)

    parent_number, extra_ancestors, direct_children = extract_issue_lineage_links(
        issue, metadata=meta
    )
    if all_issues is not None:
        parents_of, children_of = build_lineage_graph(all_issues=all_issues)
        # Merge reverse links discovered from other issues on the board.
        direct_children = set(direct_children) | set(children_of.get(issue.number, ()))
        if parent_number is None and parents_of.get(issue.number):
            parent_number = min(parents_of[issue.number])
        ancestors = collect_reachable_nodes(issue.number, parents_of)
        descendants = collect_reachable_nodes(issue.number, children_of)
    else:
        ancestors = set(extra_ancestors)
        if parent_number is not None:
            ancestors.add(parent_number)
        descendants = set(direct_children)

    return ActiveRunScope(
        issue_number=issue.number,
        parent_number=parent_number,
        child_numbers=frozenset(direct_children),
        path_hints=path_hints,
        subsystems=subsystems,
        ancestor_numbers=frozenset(ancestors),
        descendant_numbers=frozenset(descendants),
    )


def coerce_active_run_scope(raw: ActiveRunScope | Mapping[str, Any]) -> ActiveRunScope:
    """Normalize an `ActiveRunScope` or worker slot dictionary into an `ActiveRunScope`."""
    if isinstance(raw, ActiveRunScope):
        norm_paths = _normalize_scope_paths(raw.path_hints)
        subsystems = _compute_scope_subsystems(norm_paths, raw.subsystems)
        return ActiveRunScope(
            issue_number=int(raw.issue_number),
            parent_number=(
                raw.parent_number
                if raw.parent_number is not None and raw.parent_number != raw.issue_number
                else None
            ),
            child_numbers=frozenset(n for n in raw.child_numbers if n > 0 and n != raw.issue_number),
            path_hints=norm_paths,
            subsystems=subsystems,
            ancestor_numbers=frozenset(
                n for n in raw.ancestor_numbers if n > 0 and n != raw.issue_number
            ),
            descendant_numbers=frozenset(
                n for n in raw.descendant_numbers if n > 0 and n != raw.issue_number
            ),
        )

    issue_num = int(raw["issue_number"])
    parent_num = _parse_positive_issue_int(raw.get("parent_number"))
    if parent_num == issue_num:
        parent_num = None
    children = _parse_issue_int_collection(raw.get("child_numbers"))
    children.discard(issue_num)
    ancestors = _parse_issue_int_collection(raw.get("ancestor_numbers"))
    if parent_num is not None:
        ancestors.add(parent_num)
    ancestors.discard(issue_num)
    descendants = _parse_issue_int_collection(raw.get("descendant_numbers")) | children
    descendants.discard(issue_num)

    raw_paths_obj = raw.get("path_hints") or ()
    raw_paths_list = (
        [str(p) for p in raw_paths_obj if isinstance(p, str)]
        if isinstance(raw_paths_obj, Collection) and not isinstance(raw_paths_obj, (str, bytes))
        else []
    )
    path_hints = _normalize_scope_paths(raw_paths_list)

    raw_subsystems_obj = raw.get("subsystems") or ()
    raw_subsystems_list = (
        [str(s) for s in raw_subsystems_obj if isinstance(s, str)]
        if isinstance(raw_subsystems_obj, Collection)
        and not isinstance(raw_subsystems_obj, (str, bytes))
        else []
    )
    subsystems = _compute_scope_subsystems(path_hints, raw_subsystems_list)

    return ActiveRunScope(
        issue_number=issue_num,
        parent_number=parent_num,
        child_numbers=frozenset(children),
        path_hints=path_hints,
        subsystems=subsystems,
        ancestor_numbers=frozenset(ancestors),
        descendant_numbers=frozenset(descendants),
    )


def merge_active_run_scopes(
    base: ActiveRunScope,
    update: ActiveRunScope | None = None,
    *,
    extra_files: Collection[str] = (),
) -> ActiveRunScope:
    """Merge two scopes for the same issue, preserving live Plan `files_to_modify` refinements."""
    issue_num = base.issue_number
    parent_num = base.parent_number
    if parent_num is None and update is not None and update.parent_number != issue_num:
        parent_num = update.parent_number

    children = set(base.child_numbers)
    ancestors = set(base.ancestor_numbers)
    descendants = set(base.descendant_numbers)
    paths = set(base.path_hints)
    explicit_subsystems = set(base.subsystems)

    if update is not None:
        children.update(update.child_numbers)
        ancestors.update(update.ancestor_numbers)
        descendants.update(update.descendant_numbers)
        paths.update(update.path_hints)
        explicit_subsystems.update(update.subsystems)

    paths.update(_normalize_scope_paths(extra_files))
    if parent_num is not None:
        ancestors.add(parent_num)
    descendants.update(children)
    children.discard(issue_num)
    ancestors.discard(issue_num)
    descendants.discard(issue_num)

    subsystems = _compute_scope_subsystems(paths, explicit_subsystems)
    return ActiveRunScope(
        issue_number=issue_num,
        parent_number=parent_num,
        child_numbers=frozenset(children),
        path_hints=frozenset(paths),
        subsystems=subsystems,
        ancestor_numbers=frozenset(ancestors),
        descendant_numbers=frozenset(descendants),
    )
