"""Thread-safe runtime controller and SSE event hub for the SoftwareFactory web UI."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from software_factory.audit import AuditStore
from software_factory.config import FactoryConfig
from software_factory.github_client import GitHubControlPlane, RestGitHubClient
from software_factory.models import RunSummary
from software_factory.orchestrator import FactoryOrchestrator
from software_factory.ui.board import build_board_payload, build_issue_detail_payload

logger = logging.getLogger(__name__)

CustomRunnerFn = Callable[
    [int | None, bool, str, Callable[[dict[str, Any]], None]],
    RunSummary | None,
]


class _RuntimeLogHandler(logging.Handler):
    """Forwards `software_factory` logger records to the UI runtime event hub."""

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
        demo_mode: bool = False,
        demo_merge_fn: Callable[[int], dict[str, Any]] | None = None,
        board_cache_ttl_seconds: float | None = None,
    ) -> None:
        self.config = config
        self.demo_mode = demo_mode
        self._custom_runner = custom_runner
        self._demo_merge_fn = demo_merge_fn
        self._orchestrator_factory = orchestrator_factory

        self.audit = audit or AuditStore(
            db_path=config.audit_db_path,
            artifacts_dir=config.audit_artifacts_dir,
        )
        self._github_instance: GitHubControlPlane | None = github
        self._board_cache_ttl = (
            0.0 if demo_mode else (board_cache_ttl_seconds if board_cache_ttl_seconds is not None else 5.0)
        )

        self._lock = threading.RLock()
        self._worker_running = False
        self._worker_thread: threading.Thread | None = None
        self._active_run: dict[str, Any] | None = None
        self._last_run: dict[str, Any] | None = None
        self._last_error: str | None = None

        self._daemon_thread: threading.Thread | None = None
        self._daemon_stop = threading.Event()
        self._daemon_state: dict[str, Any] = {
            "running": False,
            "interval_seconds": config.poll_interval_seconds,
            "profile": config.active_profile,
            "polls": 0,
            "completed_runs": 0,
            "started_at": None,
            "next_poll_at": None,
        }

        self._logs: deque[dict[str, Any]] = deque(maxlen=400)
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = []

        self._board_cache: dict[str, Any] | None = None
        self._board_cache_at: float = 0.0

        self._log_handler = _RuntimeLogHandler(self)
        self._log_handler.setFormatter(logging.Formatter("%(message)s"))
        pkg_logger = logging.getLogger("software_factory")
        pkg_logger.addHandler(self._log_handler)
        if pkg_logger.level == logging.NOTSET or pkg_logger.level > logging.INFO:
            pkg_logger.setLevel(logging.INFO)

        # Hydrate last_run from AuditStore if available.
        recent = self.audit.list_runs(limit=1)
        if recent:
            self._last_run = recent[0].model_dump()

    @property
    def github(self) -> GitHubControlPlane:
        if self._github_instance is None:
            self._github_instance = RestGitHubClient(repo=self.config.target_repo)
        return self._github_instance

    def close(self) -> None:
        self.stop_daemon()
        logging.getLogger("software_factory").removeHandler(self._log_handler)

    # ------------------------------------------------------------------
    # Pub/sub & logging
    # ------------------------------------------------------------------

    def subscribe(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=250)
        with self._lock:
            self._subscribers.append((loop, queue))
        return loop, queue

    def unsubscribe(
        self, sub: tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]
    ) -> None:
        with self._lock:
            if sub in self._subscribers:
                self._subscribers.remove(sub)

    def broadcast(self, event: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            if loop.is_closed():
                continue

            def _put(q: asyncio.Queue[dict[str, Any]] = queue, ev: dict[str, Any] = event) -> None:
                if q.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(ev)

            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_put)

    def push_log(
        self,
        *,
        level: str,
        logger_name: str,
        message: str,
        run_id: str | None = None,
    ) -> None:
        entry = {
            "type": "log",
            "timestamp": datetime.now(UTC).isoformat(),
            "level": level,
            "logger": logger_name,
            "message": message,
            "run_id": run_id or (self._active_run["run_id"] if self._active_run else None),
        }
        with self._lock:
            self._logs.append(entry)
        self.broadcast(entry)

    # ------------------------------------------------------------------
    # Pipeline event handling
    # ------------------------------------------------------------------

    def handle_pipeline_event(self, event: dict[str, Any]) -> None:
        ev_type = event.get("type", "")
        with self._lock:
            if ev_type == "run_started":
                self._active_run = {
                    "run_id": event.get("run_id", ""),
                    "issue_number": event.get("issue_number"),
                    "issue_title": event.get("issue_title", ""),
                    "branch_name": event.get("branch_name", ""),
                    "is_rework": bool(event.get("is_rework", False)),
                    "profile": event.get("profile") or self.config.active_profile,
                    "current_stage": "init",
                    "rework_cycles": 0,
                    "max_rework_cycles": event.get(
                        "max_rework_cycles", self.config.guardrails.max_rework_cycles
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
                    "started_at": event.get("timestamp", datetime.now(UTC).isoformat()),
                    "stages": [],
                    "rework_events": [],
                }
                self._invalidate_board_cache_unlocked()
            elif ev_type == "stage_started" and self._active_run is not None:
                self._active_run["current_stage"] = event.get("stage", "init")
                if "rework_cycles" in event:
                    self._active_run["rework_cycles"] = event["rework_cycles"]
                if isinstance(event.get("usage"), dict):
                    self._active_run["usage"] = event["usage"]
            elif ev_type == "stage_completed" and self._active_run is not None:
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
                        "timestamp": event.get("timestamp", ""),
                    }
                )
                if isinstance(event.get("total_usage"), dict):
                    self._active_run["usage"] = event["total_usage"]
            elif ev_type == "rework_triggered" and self._active_run is not None:
                self._active_run["rework_cycles"] = event.get(
                    "rework_cycles", self._active_run["rework_cycles"]
                )
                self._active_run["rework_events"].append(
                    {
                        "rework_cycles": event.get("rework_cycles", 0),
                        "rejecting_gate": event.get("rejecting_gate", ""),
                        "feedback": event.get("feedback", ""),
                        "timestamp": event.get("timestamp", ""),
                    }
                )
            elif ev_type == "run_finished":
                if isinstance(event.get("summary"), dict):
                    self._last_run = event["summary"]
                self._active_run = None
                self._invalidate_board_cache_unlocked()

        self.broadcast(event)
        if ev_type in {"run_started", "run_finished"}:
            self.broadcast({"type": "board_updated", "timestamp": datetime.now(UTC).isoformat()})

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def _invalidate_board_cache_unlocked(self) -> None:
        self._board_cache = None
        self._board_cache_at = 0.0

    def invalidate_board_cache(self) -> None:
        with self._lock:
            self._invalidate_board_cache_unlocked()

    def get_overview(self) -> dict[str, Any]:
        active_profile = self.config.get_active_profile()
        roles_summary = {
            role.value: {
                "model": active_profile.resolve_role(role).model,
                "max_tool_steps": active_profile.resolve_role(role).max_tool_steps,
                "max_tokens": active_profile.resolve_role(role).max_tokens,
            }
            for role in (
                # Preserve pipeline execution order
                *sorted(active_profile.roles.keys(), key=lambda r: r.value),
            )
        }
        return {
            "target_repo": self.config.target_repo,
            "default_branch": self.config.default_branch,
            "demo_mode": self.demo_mode,
            "active_profile": self.config.active_profile,
            "available_profiles": sorted(self.config.profiles.keys()),
            "poll_interval_seconds": self.config.poll_interval_seconds,
            "guardrails": self.config.guardrails.model_dump(),
            "roles": roles_summary,
            "runtime": self.get_runtime_state(),
        }

    def get_runtime_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "worker_state": "running" if self._worker_running else "idle",
                "active_run": dict(self._active_run) if self._active_run is not None else None,
                "last_run": dict(self._last_run) if self._last_run is not None else None,
                "last_error": self._last_error,
                "daemon": dict(self._daemon_state),
                "recent_logs": list(self._logs)[-120:],
            }

    def get_board(self, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if (
                not force_refresh
                and self._board_cache is not None
                and self._board_cache_ttl > 0
                and (now - self._board_cache_at) < self._board_cache_ttl
            ):
                return self._board_cache

        issues = self.github.list_issues(state="all")
        open_prs = self.github.list_open_prs()
        payload = build_board_payload(issues=issues, open_prs=open_prs, audit=self.audit)
        payload["fetched_at"] = datetime.now(UTC).isoformat()

        with self._lock:
            self._board_cache = payload
            self._board_cache_at = now
        return payload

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
        )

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
    ) -> RunSummary | None:
        cfg = self._build_run_config(profile)

        def _event_wrapper(ev: dict[str, Any]) -> None:
            if ev.get("type") == "run_started" and "profile" not in ev:
                ev = {**ev, "profile": cfg.active_profile}
            self.handle_pipeline_event(ev)

        if self._custom_runner is not None:
            return self._custom_runner(
                issue_number, force_rework, cfg.active_profile, _event_wrapper
            )

        if self._orchestrator_factory is not None:
            orchestrator = self._orchestrator_factory(cfg, _event_wrapper)
        else:
            orchestrator = FactoryOrchestrator(
                config=cfg,
                github=self.github,
                audit=self.audit,
                on_event=_event_wrapper,
            )

        if issue_number is not None:
            return orchestrator.run_issue(issue_number, force_rework=force_rework)
        return orchestrator.run_next()

    def _launch_single_run(
        self,
        *,
        issue_number: int | None,
        force_rework: bool = False,
        profile: str | None = None,
    ) -> dict[str, Any]:
        # Validate profile upfront before spawning thread.
        cfg = self._build_run_config(profile)
        with self._lock:
            if self._worker_running:
                active = self._active_run
                msg = (
                    f"Factory worker is already running issue #{active['issue_number']}"
                    if active
                    else "Factory worker is currently busy"
                )
                raise RuntimeError(msg)
            self._worker_running = True
            self._last_error = None

        self.broadcast(
            {
                "type": "worker_state",
                "worker_state": "running",
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )

        def _worker() -> None:
            try:
                summary = self._execute_sync(
                    issue_number=issue_number,
                    force_rework=force_rework,
                    profile=cfg.active_profile,
                )
                if summary is None:
                    self.push_log(
                        level="info",
                        logger_name="software_factory.ui",
                        message="No eligible issues found in queue.",
                    )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Factory run failed: %s", exc)
                with self._lock:
                    self._last_error = str(exc)
                    self._active_run = None
                self.broadcast(
                    {
                        "type": "run_error",
                        "error": str(exc),
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
            finally:
                with self._lock:
                    self._worker_running = False
                    self._invalidate_board_cache_unlocked()
                self.broadcast(
                    {
                        "type": "worker_state",
                        "worker_state": "idle",
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                self.broadcast(
                    {"type": "board_updated", "timestamp": datetime.now(UTC).isoformat()}
                )

        thread = threading.Thread(target=_worker, name="factory-ui-worker", daemon=True)
        self._worker_thread = thread
        thread.start()
        return {
            "started": True,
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
    ) -> dict[str, Any]:
        return self._launch_single_run(
            issue_number=issue_number, force_rework=force_rework, profile=profile
        )

    def start_daemon(
        self,
        interval_seconds: int | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        cfg = self._build_run_config(profile)
        interval = max(
            2, interval_seconds if interval_seconds is not None else cfg.poll_interval_seconds
        )
        with self._lock:
            if self._daemon_state["running"]:
                return dict(self._daemon_state)
            self._daemon_stop.clear()
            self._daemon_state = {
                "running": True,
                "interval_seconds": interval,
                "profile": cfg.active_profile,
                "polls": 0,
                "completed_runs": 0,
                "started_at": datetime.now(UTC).isoformat(),
                "next_poll_at": None,
            }
            snapshot = dict(self._daemon_state)

        self.push_log(
            level="info",
            logger_name="software_factory.daemon",
            message=f"Daemon started (profile={cfg.active_profile}, interval={interval}s).",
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
                ran_issue = False
                with self._lock:
                    self._daemon_state["polls"] += 1
                    self._daemon_state["next_poll_at"] = None
                    busy = self._worker_running
                    if not busy:
                        self._worker_running = True
                        self._last_error = None

                if not busy:
                    self.broadcast(
                        {
                            "type": "worker_state",
                            "worker_state": "running",
                            "timestamp": datetime.now(UTC).isoformat(),
                        }
                    )
                    try:
                        summary = self._execute_sync(
                            issue_number=None,
                            force_rework=False,
                            profile=cfg.active_profile,
                        )
                        if summary is not None:
                            ran_issue = True
                            with self._lock:
                                self._daemon_state["completed_runs"] += 1
                    except Exception as exc:  # noqa: BLE001
                        logger.exception("Daemon poll error: %s", exc)
                        with self._lock:
                            self._last_error = str(exc)
                            self._active_run = None
                        self.broadcast(
                            {
                                "type": "run_error",
                                "error": str(exc),
                                "timestamp": datetime.now(UTC).isoformat(),
                            }
                        )
                    finally:
                        with self._lock:
                            self._worker_running = False
                            self._invalidate_board_cache_unlocked()
                        self.broadcast(
                            {
                                "type": "worker_state",
                                "worker_state": "idle",
                                "timestamp": datetime.now(UTC).isoformat(),
                            }
                        )
                        self.broadcast(
                            {"type": "board_updated", "timestamp": datetime.now(UTC).isoformat()}
                        )

                if self._daemon_stop.is_set():
                    break

                if ran_issue:
                    # Immediately check for the next eligible item when work was completed.
                    with self._lock:
                        ds = dict(self._daemon_state)
                    self.broadcast(
                        {
                            "type": "daemon_state",
                            "daemon": ds,
                            "timestamp": datetime.now(UTC).isoformat(),
                        }
                    )
                    if self._daemon_stop.wait(1.0):
                        break
                    continue

                next_at = (datetime.now(UTC) + timedelta(seconds=interval)).isoformat()
                with self._lock:
                    self._daemon_state["next_poll_at"] = next_at
                    ds = dict(self._daemon_state)
                self.broadcast(
                    {
                        "type": "daemon_state",
                        "daemon": ds,
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
                if self._daemon_stop.wait(interval):
                    break

            with self._lock:
                self._daemon_state["running"] = False
                self._daemon_state["next_poll_at"] = None
                ds = dict(self._daemon_state)
            self.push_log(
                level="info",
                logger_name="software_factory.daemon",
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
        with self._lock:
            self._daemon_state["running"] = False
            self._daemon_state["next_poll_at"] = None
            snapshot = dict(self._daemon_state)
        self.broadcast(
            {
                "type": "daemon_state",
                "daemon": snapshot,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return snapshot

    def demo_merge_pr(self, issue_number: int) -> dict[str, Any]:
        if not self.demo_mode or self._demo_merge_fn is None:
            raise RuntimeError("Simulated PR merge is only available in --demo mode.")
        result = self._demo_merge_fn(issue_number)
        self.invalidate_board_cache()
        self.push_log(
            level="info",
            logger_name="software_factory.demo",
            message=f"Simulated out-of-band merge for issue #{issue_number} — closed issue and refreshed DAG.",
        )
        self.broadcast({"type": "board_updated", "timestamp": datetime.now(UTC).isoformat()})
        return result
