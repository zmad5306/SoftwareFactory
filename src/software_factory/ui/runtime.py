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
from pathlib import Path
from typing import Any

from software_factory.audit import AuditStore
from software_factory.config import FactoryConfig
from software_factory.github_client import GitHubControlPlane, RestGitHubClient
from software_factory.models import RoleName, RunSummary
from software_factory.orchestrator import FactoryOrchestrator
from software_factory.ui.board import build_board_payload, build_issue_detail_payload
from software_factory.ui.repos import (
    UISettingsStore,
    fetch_github_user_repos,
    scan_local_repos,
    validate_repo_full_name,
)

logger = logging.getLogger(__name__)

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
        custom_uat_runner: CustomUATRunnerFn | None = None,
        demo_mode: bool = False,
        demo_merge_fn: Callable[[int], dict[str, Any]] | None = None,
        board_cache_ttl_seconds: float | None = None,
    ) -> None:
        self.config = config
        self.demo_mode = demo_mode
        self._custom_runner = custom_runner
        self._custom_uat_runner = custom_uat_runner
        self._demo_merge_fn = demo_merge_fn
        self._orchestrator_factory = orchestrator_factory

        self._initial_target_repo = config.target_repo
        self._initial_default_branch = config.default_branch
        self._initial_clone_url = config.repo_clone_url
        self._settings_store = UISettingsStore(config.ui_settings_path)
        self._repos_dir: Path | None = config.repos_dir
        self._custom_repos: list[dict[str, Any]] = []

        if not demo_mode:
            saved = self._settings_store.load()
            if saved.get("repos_dir"):
                self._repos_dir = Path(str(saved["repos_dir"]))
                self.config.repos_dir = self._repos_dir
            if saved.get("custom_repos"):
                self._custom_repos = list(saved["custom_repos"])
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

        # Hydrate last_run from AuditStore for active repo if available.
        recent = self.audit.list_runs(limit=1, target_repo=self.config.target_repo)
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

    def _init_active_run_unlocked(self, event: dict[str, Any], ts: str) -> dict[str, Any]:
        return {
            "run_id": event.get("run_id", ""),
            "issue_number": event.get("issue_number"),
            "issue_title": event.get("issue_title", ""),
            "branch_name": event.get("branch_name", ""),
            "is_rework": bool(event.get("is_rework", False)),
            "profile": event.get("profile") or self.config.active_profile,
            "current_stage": "workspace_prep" if event.get("type") == "workspace_prep" else "init",
            "current_phase": "workspace_prep" if event.get("type") == "workspace_prep" else "init",
            "current_action": event.get("message") or "Initializing pipeline...",
            "current_step": 0,
            "max_steps": 0,
            "active_model": "",
            "rework_cycles": 0,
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
            "started_at": ts,
            "stage_started_at": ts,
            "action_started_at": ts,
            "last_activity_at": ts,
            "dev_commands": [],
            "qa_commands": [],
            "review_routing": None,
            "activities": [],
            "stages": [],
            "rework_events": [],
        }

    def _append_activity_unlocked(self, item: dict[str, Any]) -> None:
        if self._active_run is None:
            return
        activities: list[dict[str, Any]] = self._active_run["activities"]
        activities.append(item)
        if len(activities) > 45:
            del activities[:-45]

    def handle_pipeline_event(self, event: dict[str, Any]) -> None:
        ev_type = event.get("type", "")
        ts = str(event.get("timestamp") or datetime.now(UTC).isoformat())
        active_snapshot: dict[str, Any] | None = None

        with self._lock:
            if ev_type == "workspace_prep":
                if self._active_run is None or self._active_run.get("run_id") != event.get("run_id"):
                    self._active_run = self._init_active_run_unlocked(event, ts)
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
                    self._active_run["current_stage"] = "init"
                    self._active_run["current_phase"] = "starting"
                    self._active_run["current_action"] = "Starting 6-role LangGraph pipeline..."
                    self._active_run["action_started_at"] = ts
                    self._active_run["last_activity_at"] = ts
                else:
                    self._active_run = self._init_active_run_unlocked(event, ts)
                self._invalidate_board_cache_unlocked()

            elif ev_type == "stage_started" and self._active_run is not None:
                stage = str(event.get("stage") or "init")
                self._active_run["current_stage"] = stage
                self._active_run["current_phase"] = "stage_starting"
                self._active_run["current_action"] = f"Starting {stage.replace('_', ' ')}..."
                self._active_run["current_step"] = 0
                self._active_run["max_steps"] = 0
                self._active_run["stage_started_at"] = ts
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                if stage == "developer":
                    self._active_run["dev_commands"] = []
                    self._active_run["qa_commands"] = []
                elif stage in {"qa_gate", "qa_tester"}:
                    self._active_run["qa_commands"] = []
                if "rework_cycles" in event:
                    self._active_run["rework_cycles"] = event["rework_cycles"]
                if isinstance(event.get("usage"), dict):
                    self._active_run["usage"] = event["usage"]

            elif ev_type == "step_started" and self._active_run is not None:
                step = int(event.get("step") or 0)
                max_steps = int(event.get("max_steps") or 0)
                model = str(event.get("model") or "")
                is_final = bool(event.get("is_final_turn"))
                self._active_run["current_step"] = step
                self._active_run["max_steps"] = max_steps
                self._active_run["active_model"] = model
                self._active_run["current_phase"] = "llm_thinking"
                self._active_run["current_action"] = (
                    f"Waiting on {model} (final JSON turn {step}/{max_steps})..."
                    if is_final
                    else f"Waiting on {model} (step {step}/{max_steps})..."
                )
                self._active_run["action_started_at"] = ts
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
                if isinstance(event.get("total_usage"), dict):
                    self._active_run["usage"] = event["total_usage"]
                self._active_run["last_activity_at"] = ts
                self._active_run["action_started_at"] = ts
                if tc_count > 0:
                    self._active_run["current_phase"] = "tool_dispatch"
                    self._active_run["current_action"] = (
                        f"Model returned {tc_count} tool call(s) in {elapsed:.1f}s"
                    )
                else:
                    self._active_run["current_phase"] = "parsing_output"
                    self._active_run["current_action"] = (
                        f"Parsing structured output ({elapsed:.1f}s)"
                    )
                self._append_activity_unlocked(
                    {
                        "kind": "repair" if event.get("is_json_repair") else "llm",
                        "role": str(event.get("role") or ""),
                        "label": (
                            "JSON repair response"
                            if event.get("is_json_repair")
                            else f"Model step {step}/{max_steps}"
                        ),
                        "detail": (
                            f"{tc_count} tool call(s)"
                            if tc_count > 0
                            else "Final structured response"
                        ),
                        "status": "ok",
                        "elapsed_seconds": elapsed,
                        "tokens": step_tokens,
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
                            "Loop detector intervened"
                            if event.get("blocked_loop")
                            else str(event.get("output_preview") or "")
                        ),
                        "status": "warn" if loop_warn else ("ok" if ok else "error"),
                        "elapsed_seconds": elapsed,
                        "timestamp": ts,
                    }
                )

            elif ev_type == "json_repair_started" and self._active_run is not None:
                attempt = int(event.get("attempt") or 1)
                max_attempts = int(event.get("max_attempts") or 1)
                self._active_run["current_phase"] = "json_repair"
                self._active_run["current_action"] = (
                    f"Repairing structured JSON output (retry {attempt}/{max_attempts})..."
                )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "repair",
                        "role": str(event.get("role") or ""),
                        "label": f"JSON parse repair {attempt}/{max_attempts}",
                        "detail": str(event.get("error") or ""),
                        "status": "warn",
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
                self._active_run["current_action"] = f"Local check {idx}/{total}: {name} (`{cmd}`)"
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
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
                self._active_run["last_activity_at"] = ts
                self._active_run["action_started_at"] = ts
                updated = False
                for dcmd in reversed(self._active_run["dev_commands"]):
                    if dcmd["name"] == name and dcmd["status"] == "running":
                        dcmd["status"] = "passed" if passed else "failed"
                        dcmd["exit_code"] = exit_code
                        dcmd["duration_seconds"] = duration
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
                        }
                    )
                self._append_activity_unlocked(
                    {
                        "kind": "check",
                        "role": "developer",
                        "label": f"Local `{name}` ({cmd})",
                        "detail": f"exit {exit_code}",
                        "status": "ok" if passed else "error",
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
                        f"Same local failure repeated ({same_streak}/{max_streak}) — "
                        "resetting to fresh context..."
                    )
                else:
                    self._active_run["current_action"] = (
                        f"Local check #{attempt} failed — Developer fixing in-place..."
                    )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "check",
                        "role": "developer",
                        "label": (
                            f"Local check #{attempt} stalled ({same_streak}/{max_streak})"
                            if stagnant and max_streak > 0
                            else f"Local check #{attempt} failed (fixing in-place)"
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
                self._active_run["current_action"] = f"QA check {idx}/{total}: {name} (`{cmd}`)"
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._active_run["qa_commands"].append(
                    {
                        "name": name,
                        "command": cmd,
                        "status": "running",
                        "exit_code": None,
                        "duration_seconds": None,
                    }
                )

            elif ev_type == "qa_command_completed" and self._active_run is not None:
                name = str(event.get("name") or "")
                cmd = str(event.get("command") or "")
                passed = bool(event.get("passed", False))
                exit_code = int(event.get("exit_code") or 0)
                duration = float(event.get("duration_seconds") or 0.0)
                self._active_run["last_activity_at"] = ts
                self._active_run["action_started_at"] = ts
                updated = False
                for qcmd in reversed(self._active_run["qa_commands"]):
                    if qcmd["name"] == name and qcmd["status"] == "running":
                        qcmd["status"] = "passed" if passed else "failed"
                        qcmd["exit_code"] = exit_code
                        qcmd["duration_seconds"] = duration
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
                        }
                    )
                self._append_activity_unlocked(
                    {
                        "kind": "qa",
                        "role": "qa_tester",
                        "label": f"QA `{name}` ({cmd})",
                        "detail": f"exit {exit_code}",
                        "status": "ok" if passed else "error",
                        "elapsed_seconds": duration,
                        "timestamp": ts,
                    }
                )

            elif ev_type == "review_routing" and self._active_run is not None:
                reviewers = list(event.get("reviewers") or [])
                protected = list(event.get("protected_paths_hit") or [])
                reasons = dict(event.get("reasons") or {})
                self._active_run["review_routing"] = {
                    "reviewers": reviewers,
                    "protected_paths_hit": protected,
                    "reasons": reasons,
                }
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "routing",
                        "role": "specialist_reviewers",
                        "label": "Routed specialists: " + ", ".join(reviewers),
                        "detail": (
                            f"Protected paths: {', '.join(protected)}"
                            if protected
                            else f"{len(event.get('touched_files') or [])} file(s) changed"
                        ),
                        "status": "warn" if protected else "ok",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "uat_cli_started" and self._active_run is not None:
                provider = str(event.get("provider") or "")
                model = str(event.get("model") or "")
                effort = str(event.get("effort") or "")
                skill = str(event.get("skill") or "")
                self._active_run["current_stage"] = "external_uat"
                self._active_run["current_phase"] = "uat_cli_running"
                self._active_run["active_model"] = f"{provider}/{model} ({effort})"
                skill_part = f" via /{skill}" if skill else ""
                self._active_run["current_action"] = (
                    f"Running external UAT ({provider}/{model}, effort={effort}{skill_part})..."
                )
                self._active_run["action_started_at"] = ts
                self._active_run["last_activity_at"] = ts
                self._append_activity_unlocked(
                    {
                        "kind": "qa",
                        "role": "external_uat",
                        "label": f"External UAT: {provider}/{model} ({effort})",
                        "detail": f"Skill: {skill}" if skill else "Default UAT contract",
                        "status": "running",
                        "timestamp": ts,
                    }
                )

            elif ev_type == "stage_completed" and self._active_run is not None:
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
                self._append_activity_unlocked(
                    {
                        "kind": "stage",
                        "role": str(event.get("role") or ""),
                        "label": f"Stage complete: {event.get('decision', '')}",
                        "detail": str(event.get("summary") or ""),
                        "status": (
                            "error"
                            if event.get("decision")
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
                if "stagnant_cycles" in event:
                    self._active_run["stagnant_cycles"] = event["stagnant_cycles"]
                self._active_run["rework_events"].append(
                    {
                        "rework_cycles": event.get("rework_cycles", 0),
                        "stagnant_cycles": event.get("stagnant_cycles", 0),
                        "made_progress": event.get("made_progress", True),
                        "rejecting_gate": event.get("rejecting_gate", ""),
                        "feedback": event.get("feedback", ""),
                        "timestamp": ts,
                    }
                )

            elif ev_type == "run_finished":
                if isinstance(event.get("summary"), dict):
                    self._last_run = event["summary"]
                self._active_run = None
                self._invalidate_board_cache_unlocked()

            if self._active_run is not None:
                active_snapshot = {
                    **self._active_run,
                    "dev_commands": list(self._active_run["dev_commands"]),
                    "qa_commands": list(self._active_run["qa_commands"]),
                    "activities": list(self._active_run["activities"]),
                    "stages": list(self._active_run["stages"]),
                    "rework_events": list(self._active_run["rework_events"]),
                }

        outbound = {**event, "active_run": active_snapshot} if active_snapshot is not None else event
        self.broadcast(outbound)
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
        from software_factory.uat.executor import default_uat_registry

        with self._lock:
            active_profile = self.config.get_active_profile()
            roles_summary = {
                role.value: {
                    "model": active_profile.resolve_role(role).model,
                    "max_tool_steps": active_profile.resolve_role(role).max_tool_steps,
                    "max_tokens": active_profile.resolve_role(role).max_tokens,
                }
                for role in RoleName
                if role != RoleName.EXTERNAL_UAT
            }
            ext_uat = self.config.external_uat
            return {
                "target_repo": self.config.target_repo,
                "default_branch": self.config.default_branch,
                "repos_dir": str(self._repos_dir) if self._repos_dir is not None else None,
                "demo_mode": self.demo_mode,
                "active_profile": self.config.active_profile,
                "available_profiles": sorted(self.config.profiles.keys()),
                "poll_interval_seconds": self.config.poll_interval_seconds,
                "guardrails": self.config.guardrails.model_dump(),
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
        payload = build_board_payload(
            issues=issues,
            open_prs=open_prs,
            audit=self.audit,
            target_repo=self.config.target_repo,
        )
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
            target_repo=self.config.target_repo,
        )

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
            logger_name="software_factory.ui",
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
                    "source": "github",
                }
            ]
        return fetch_github_user_repos()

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
            logger_name="software_factory.ui",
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
            self._invalidate_board_cache_unlocked()
            self._last_error = None
            recent = self.audit.list_runs(limit=1, target_repo=canonical)
            self._last_run = recent[0].model_dump() if recent else None
            self._save_ui_settings_unlocked()

        self.push_log(
            level="info",
            logger_name="software_factory.ui",
            message=(
                f"Switched active repository to {canonical} (branch={resolved_branch})"
                + (" — daemon paused." if daemon_was_running else ".")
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
        self.broadcast({"type": "board_updated", "timestamp": datetime.now(UTC).isoformat()})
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

    def start_run_uat(
        self,
        issue_number: int,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        skill: str | None = None,
        auto_merge: bool | None = None,
    ) -> dict[str, Any]:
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

        def _uat_worker() -> None:
            try:
                cfg = self.config.model_copy(deep=True)

                def _event_wrapper(ev: dict[str, Any]) -> None:
                    self.handle_pipeline_event(ev)

                if self._custom_uat_runner is not None:
                    self._custom_uat_runner(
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
                    else:
                        orchestrator = FactoryOrchestrator(
                            config=cfg,
                            github=self.github,
                            audit=self.audit,
                            on_event=_event_wrapper,
                        )
                    orchestrator.run_uat(
                        issue_number,
                        provider=provider,
                        model=model,
                        effort=effort,
                        skill=skill,
                        auto_merge=auto_merge,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.exception("External UAT run failed: %s", exc)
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

        thread = threading.Thread(target=_uat_worker, name="factory-ui-uat-worker", daemon=True)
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
                    poll_profile = str(
                        self._daemon_state.get("profile") or self.config.active_profile
                    )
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
                            profile=poll_profile,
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
