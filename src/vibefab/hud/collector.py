"""Normalized telemetry snapshot collector for the VibeFab USB LCD HUD.

Supports three headless data sources:
1. ``RuntimeHudCollector`` — zero-overhead in-process reader bound to
   ``FactoryRuntimeManager`` (used when running ``vibefab ui --hud``).
2. ``HttpHudCollector`` — polls a running ``vibefab ui`` server over HTTP
   (used by a standalone ``vibefab hud run --api-url http://127.0.0.1:8420``
   systemd service), gracefully falling back to local host hardware stats if
   the UI server is offline or restarting.
3. ``LocalHudCollector`` — reads local host hardware telemetry and the local
   SQLite ``AuditStore`` directly without needing ``vibefab ui`` running.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from vibefab.audit import AuditStore
from vibefab.factory_health import analyze_factory_health
from vibefab.ui.system_stats import SystemStatsCollector

if TYPE_CHECKING:
    from vibefab.config import FactoryConfig
    from vibefab.ui.runtime import FactoryRuntimeManager

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HudActiveRun:
    """Compact live status for a single active worker run."""

    run_id: str
    issue_number: int
    issue_title: str
    current_phase: str
    current_action: str
    current_step: int = 0
    max_steps: int = 0
    active_model: str = ""
    active_tier: str = "local"
    rework_cycles: int = 0
    max_rework_cycles: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    current_tps: float = 0.0
    avg_tps: float = 0.0
    streaming_state: str = "idle"
    started_at: str = ""
    paused: bool = False
    completed_phases: tuple[str, ...] = ()


@dataclass(frozen=True)
class HudRecentRun:
    """Summary of a recently completed (or failed) factory run."""

    run_id: str
    issue_number: int
    issue_title: str
    final_status: str
    pr_number: int | None = None
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    avg_tps: float = 0.0
    finished_at: str = ""


@dataclass(frozen=True)
class HudGpuStats:
    """Normalized GPU telemetry for HUD display."""

    id: str
    name: str
    vendor: str
    utilization_percent: float | None = None
    temperature_c: float | None = None
    memory_used_mb: float | None = None
    memory_total_mb: float | None = None
    vram_percent: float | None = None
    power_draw_w: float | None = None
    power_limit_w: float | None = None
    fan_speed_percent: float | None = None
    clock_mhz: float | None = None
    history: tuple[float, ...] = ()


@dataclass(frozen=True)
class HudSnapshot:
    """Complete, self-contained telemetry snapshot rendered onto one HUD frame."""

    collected_at: str
    source_mode: str  # "runtime" | "http" | "local" | "demo"
    factory_online: bool = True
    target_repo: str = ""
    active_profile: str = "local"
    worker_state: str = "idle"  # "running" | "idle" | "paused" | "offline"
    paused: bool = False
    pause_reason: str = ""
    daemon_running: bool = False
    max_parallel: int = 1

    # Factory health
    health_status: str = "healthy"  # "healthy" | "warning" | "critical"
    health_summary: str = ""
    health_alert_count: int = 0
    unread_notifications: int = 0

    # Active & recent runs
    active_runs: tuple[HudActiveRun, ...] = ()
    recent_runs: tuple[HudRecentRun, ...] = ()
    last_error: str = ""

    # Queue bucket metrics
    ready_count: int = 0
    in_progress_count: int = 0
    review_count: int = 0
    blocked_count: int = 0
    done_count: int = 0
    open_pr_count: int = 0

    # Factory KPIs (30d / recent window)
    delivered_count: int = 0
    success_rate_pct: float = 0.0
    avg_tps: float = 0.0
    local_share_pct: float = 0.0
    actual_cost_usd: float = 0.0
    net_savings_usd: float = 0.0

    # Host & compute telemetry
    hostname: str = "server"
    uptime_seconds: float | None = None
    cpu_usage_percent: float | None = None
    cpu_temp_c: float | None = None
    cpu_freq_mhz: float | None = None
    cpu_cores: int | None = None
    cpu_load_avg: tuple[float, ...] = ()
    cpu_history: tuple[float, ...] = ()
    mem_used_bytes: int | None = None
    mem_total_bytes: int | None = None
    mem_usage_percent: float | None = None
    mem_history: tuple[float, ...] = ()
    disk_usage_percent: float | None = None
    disk_used_bytes: int | None = None
    disk_total_bytes: int | None = None
    gpus: tuple[HudGpuStats, ...] = ()


class HudSnapshotSource(Protocol):
    """Protocol implemented by all HUD telemetry snapshot collectors."""

    def collect(self) -> HudSnapshot: ...


def _as_dict(val: Any) -> dict[str, Any]:
    return val if isinstance(val, dict) else {}


def _as_list(val: Any) -> list[Any]:
    return val if isinstance(val, list) else []


def _to_float(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return None


def _to_int(val: Any, default: int = 0) -> int:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, float):
        return int(val)
    return default


def _parse_active_run(raw: dict[str, Any]) -> HudActiveRun:
    usage = _as_dict(raw.get("usage"))
    tp = _as_dict(raw.get("throughput"))
    total_tokens = _to_int(usage.get("total_tokens"), 0)
    if total_tokens == 0:
        total_tokens = _to_int(usage.get("prompt_tokens"), 0) + _to_int(
            usage.get("completion_tokens"), 0
        )

    completed_phases: list[str] = []
    for st in _as_list(raw.get("stages")):
        if not isinstance(st, dict):
            continue
        status = str(st.get("status") or "").lower()
        name = str(st.get("stage") or st.get("phase") or st.get("name") or "").lower()
        if name and status in {"done", "completed", "passed", "ok", "skipped"}:
            completed_phases.append(name)

    return HudActiveRun(
        run_id=str(raw.get("run_id") or ""),
        issue_number=_to_int(raw.get("issue_number"), 0),
        issue_title=str(raw.get("issue_title") or ""),
        current_phase=str(raw.get("current_phase") or raw.get("current_stage") or "init"),
        current_action=str(raw.get("current_action") or ""),
        current_step=_to_int(raw.get("current_step"), 0),
        max_steps=_to_int(raw.get("max_steps"), 0),
        active_model=str(raw.get("active_model") or ""),
        active_tier=str(raw.get("active_tier") or "local"),
        rework_cycles=_to_int(raw.get("rework_cycles"), 0),
        max_rework_cycles=_to_int(raw.get("max_rework_cycles"), 0),
        total_tokens=total_tokens,
        estimated_cost_usd=float(_to_float(usage.get("estimated_cost_usd")) or 0.0),
        current_tps=float(_to_float(tp.get("current_tps")) or _to_float(tp.get("last_tps")) or 0.0),
        avg_tps=float(
            _to_float(tp.get("avg_tps")) or _to_float(tp.get("avg_tokens_per_second")) or 0.0
        ),
        streaming_state=str(tp.get("streaming_state") or "idle"),
        started_at=str(raw.get("started_at") or ""),
        paused=bool(raw.get("paused", False)),
        completed_phases=tuple(completed_phases),
    )


def _parse_recent_run(raw: dict[str, Any]) -> HudRecentRun:
    usage = _as_dict(raw.get("usage"))
    tp = _as_dict(raw.get("throughput"))
    total_tokens = _to_int(raw.get("total_tokens"), 0)
    if total_tokens == 0:
        total_tokens = _to_int(usage.get("total_tokens"), 0)
    if total_tokens == 0:
        total_tokens = _to_int(usage.get("prompt_tokens"), 0) + _to_int(
            usage.get("completion_tokens"), 0
        )

    pr_num_raw = raw.get("pr_number")
    pr_num = int(pr_num_raw) if isinstance(pr_num_raw, int) else None
    cost_val = _to_float(raw.get("estimated_cost_usd"))
    if cost_val is None:
        cost_val = _to_float(usage.get("estimated_cost_usd"))
    tps_val = _to_float(raw.get("avg_tokens_per_second"))
    if tps_val is None:
        tps_val = _to_float(tp.get("avg_tokens_per_second")) or _to_float(tp.get("avg_tps"))
    return HudRecentRun(
        run_id=str(raw.get("run_id") or ""),
        issue_number=_to_int(raw.get("issue_number"), 0),
        issue_title=str(raw.get("issue_title") or ""),
        final_status=str(raw.get("final_status") or "unknown"),
        pr_number=pr_num,
        total_tokens=total_tokens,
        estimated_cost_usd=float(cost_val or 0.0),
        avg_tps=float(tps_val or 0.0),
        finished_at=str(raw.get("finished_at") or raw.get("started_at") or ""),
    )


def _parse_system_stats(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    cpu = _as_dict(raw.get("cpu"))
    mem = _as_dict(raw.get("memory"))
    disk = _as_dict(raw.get("disk"))
    gpus_raw = _as_list(raw.get("gpus"))

    gpus: list[HudGpuStats] = []
    for g in gpus_raw:
        if not isinstance(g, dict):
            continue
        hist_raw = _as_list(g.get("history"))
        gpus.append(
            HudGpuStats(
                id=str(g.get("id") or f"gpu:{len(gpus)}"),
                name=str(g.get("name") or "GPU"),
                vendor=str(g.get("vendor") or "unknown"),
                utilization_percent=_to_float(g.get("utilization_percent")),
                temperature_c=_to_float(g.get("temperature_c")),
                memory_used_mb=_to_float(g.get("memory_used_mb")),
                memory_total_mb=_to_float(g.get("memory_total_mb")),
                vram_percent=_to_float(g.get("vram_percent")),
                power_draw_w=_to_float(g.get("power_draw_w")),
                power_limit_w=_to_float(g.get("power_limit_w")),
                fan_speed_percent=_to_float(g.get("fan_speed_percent")),
                clock_mhz=_to_float(g.get("clock_mhz")),
                history=tuple(float(v) for v in hist_raw if isinstance(v, (int, float))),
            )
        )

    load_raw = _as_list(cpu.get("load_avg"))
    cpu_hist_raw = _as_list(cpu.get("history"))
    mem_hist_raw = _as_list(mem.get("history"))

    return {
        "hostname": str(raw.get("hostname") or "server"),
        "uptime_seconds": _to_float(raw.get("uptime_seconds")),
        "cpu_usage_percent": _to_float(cpu.get("usage_percent")),
        "cpu_temp_c": _to_float(cpu.get("temperature_c")),
        "cpu_freq_mhz": _to_float(cpu.get("frequency_mhz")),
        "cpu_cores": _to_int(cpu.get("logical_cores"), 0) or None,
        "cpu_load_avg": tuple(float(v) for v in load_raw if isinstance(v, (int, float))),
        "cpu_history": tuple(float(v) for v in cpu_hist_raw if isinstance(v, (int, float))),
        "mem_used_bytes": _to_int(mem.get("used_bytes"), 0) or None,
        "mem_total_bytes": _to_int(mem.get("total_bytes"), 0) or None,
        "mem_usage_percent": _to_float(mem.get("usage_percent")),
        "mem_history": tuple(float(v) for v in mem_hist_raw if isinstance(v, (int, float))),
        "disk_usage_percent": _to_float(disk.get("usage_percent")),
        "disk_used_bytes": _to_int(disk.get("used_bytes"), 0) or None,
        "disk_total_bytes": _to_int(disk.get("total_bytes"), 0) or None,
        "gpus": tuple(gpus),
    }


def snapshot_from_payloads(
    *,
    source_mode: str,
    overview: dict[str, Any] | None = None,
    board: dict[str, Any] | None = None,
    dashboard: dict[str, Any] | None = None,
    system_stats: dict[str, Any] | None = None,
    recent_runs: list[dict[str, Any]] | None = None,
    factory_online: bool = True,
) -> HudSnapshot:
    """Build a normalized ``HudSnapshot`` from VibeFab API/runtime payloads."""
    ov = _as_dict(overview)
    rt = _as_dict(ov.get("runtime"))
    fh = _as_dict(ov.get("factory_health"))
    pause_info = _as_dict(rt.get("pause"))
    daemon_info = _as_dict(rt.get("daemon"))

    active_runs_raw = rt.get("active_runs")
    if not isinstance(active_runs_raw, list):
        single = rt.get("active_run")
        active_runs_raw = [single] if isinstance(single, dict) else []
    active_runs = tuple(
        _parse_active_run(r) for r in active_runs_raw if isinstance(r, dict)
    )

    paused = bool(pause_info.get("paused", False))
    pause_reason = str(pause_info.get("reason") or "")
    raw_worker_state = str(rt.get("worker_state") or "idle").lower()
    if not factory_online:
        worker_state = "offline"
    elif paused:
        worker_state = "paused"
    elif active_runs or raw_worker_state == "running":
        worker_state = "running"
    else:
        worker_state = "idle"

    # Queue counts from board payload
    bd = _as_dict(board)
    metrics = _as_dict(bd.get("metrics"))
    buckets = _as_dict(metrics.get("buckets")) or _as_dict(bd.get("buckets"))
    ready_count = _to_int(buckets.get("ready_eligible"), 0) + _to_int(
        buckets.get("changes_requested"), 0
    )
    in_progress_count = max(
        _to_int(buckets.get("in_progress"), 0),
        len(active_runs),
    )
    review_count = _to_int(buckets.get("ready_for_merge"), 0)
    blocked_count = _to_int(buckets.get("blocked"), 0) + _to_int(
        buckets.get("needs_human"), 0
    )
    done_count = _to_int(buckets.get("done"), 0)
    open_pr_count = _to_int(metrics.get("open_prs"), 0)
    open_prs_list = _as_list(bd.get("open_prs"))
    if open_pr_count == 0 and open_prs_list:
        open_pr_count = len(open_prs_list)

    # KPIs from dashboard payload (live /api/dashboard uses `effectiveness`; legacy/local uses `delivery`).
    db = _as_dict(dashboard)
    eff = _as_dict(db.get("effectiveness")) or _as_dict(db.get("delivery"))
    cost = _as_dict(db.get("cost_comparison"))
    tokens = _as_dict(db.get("tokens"))

    delivered_count = _to_int(eff.get("delivered_stories"), done_count)
    success_rate_pct = float(
        _to_float(eff.get("story_delivery_rate_pct"))
        or _to_float(eff.get("success_rate_pct"))
        or 0.0
    )
    avg_tps = float(_to_float(eff.get("avg_tokens_per_second")) or 0.0)
    if avg_tps <= 0.0 and active_runs:
        live_tps = [r.current_tps or r.avg_tps for r in active_runs if (r.current_tps or r.avg_tps) > 0]
        if live_tps:
            avg_tps = sum(live_tps) / len(live_tps)
    local_share_pct = float(_to_float(tokens.get("local_share_pct")) or 0.0)
    actual_cost_usd = float(_to_float(cost.get("actual_total_cost_usd")) or 0.0)
    net_savings_usd = float(_to_float(cost.get("net_savings_usd")) or 0.0)

    # Recent runs
    parsed_recent: list[HudRecentRun] = []
    if isinstance(recent_runs, list):
        for item in recent_runs[:5]:
            if isinstance(item, dict):
                parsed_recent.append(_parse_recent_run(item))
    else:
        last_run_raw = rt.get("last_run")
        if isinstance(last_run_raw, dict):
            parsed_recent.append(_parse_recent_run(last_run_raw))

    alerts = _as_list(fh.get("alerts"))
    sys_parsed = _parse_system_stats(system_stats)

    return HudSnapshot(
        collected_at=datetime.now(UTC).isoformat(),
        source_mode=source_mode,
        factory_online=factory_online,
        target_repo=str(ov.get("target_repo") or ""),
        active_profile=str(ov.get("active_profile") or "local"),
        worker_state=worker_state,
        paused=paused,
        pause_reason=pause_reason,
        daemon_running=bool(daemon_info.get("running", False)),
        max_parallel=max(1, _to_int(rt.get("max_parallel_issues"), 1)),
        health_status=str(fh.get("status") or "healthy"),
        health_summary=str(fh.get("summary") or ""),
        health_alert_count=len(alerts),
        unread_notifications=_to_int(rt.get("unread_notifications"), 0),
        active_runs=active_runs,
        recent_runs=tuple(parsed_recent),
        last_error=str(rt.get("last_error") or ""),
        ready_count=ready_count,
        in_progress_count=in_progress_count,
        review_count=review_count,
        blocked_count=blocked_count,
        done_count=done_count,
        open_pr_count=open_pr_count,
        delivered_count=delivered_count,
        success_rate_pct=success_rate_pct,
        avg_tps=avg_tps,
        local_share_pct=local_share_pct,
        actual_cost_usd=actual_cost_usd,
        net_savings_usd=net_savings_usd,
        **sys_parsed,
    )


class RuntimeHudCollector:
    """In-process collector reading directly from a ``FactoryRuntimeManager``."""

    def __init__(
        self,
        runtime: FactoryRuntimeManager,
        *,
        slow_refresh_seconds: float = 5.0,
    ) -> None:
        self._runtime = runtime
        self._slow_refresh_seconds = max(1.0, slow_refresh_seconds)
        self._last_slow_mono: float = 0.0
        self._cached_board: dict[str, Any] | None = None
        self._cached_dashboard: dict[str, Any] | None = None
        self._cached_runs: list[dict[str, Any]] = []

    def collect(self) -> HudSnapshot:
        overview = self._runtime.get_overview()
        system_stats = self._runtime.get_system_stats(force=False)

        now_mono = time.monotonic()
        if (
            self._cached_board is None
            or (now_mono - self._last_slow_mono) >= self._slow_refresh_seconds
        ):
            self._last_slow_mono = now_mono
            try:
                self._cached_board = self._runtime.get_board(force_refresh=False)
            except Exception as exc:  # noqa: BLE001
                logger.debug("HUD runtime board fetch skipped: %s", exc)
            try:
                self._cached_dashboard = self._runtime.get_dashboard(scope="repo", days=30)
            except Exception as exc:  # noqa: BLE001
                logger.debug("HUD runtime dashboard fetch skipped: %s", exc)
            try:
                repo = str(overview.get("target_repo") or "") or None
                runs = self._runtime.audit.list_runs(limit=5, target_repo=repo)
                self._cached_runs = [r.model_dump() for r in runs]
            except Exception as exc:  # noqa: BLE001
                logger.debug("HUD runtime recent runs fetch skipped: %s", exc)

        source_mode = "demo" if bool(overview.get("demo_mode")) else "runtime"
        return snapshot_from_payloads(
            source_mode=source_mode,
            overview=overview,
            board=self._cached_board,
            dashboard=self._cached_dashboard,
            system_stats=system_stats,
            recent_runs=self._cached_runs,
            factory_online=True,
        )


class HttpHudCollector:
    """Standalone HTTP collector polling a running ``vibefab ui`` server.

    Falls back cleanly to local host CPU/GPU/RAM/thermal telemetry whenever the
    ``vibefab ui`` HTTP server is unreachable so the LCD always displays live
    server vitals instead of going blank.
    """

    def __init__(
        self,
        api_url: str,
        *,
        timeout_seconds: float = 2.0,
        slow_refresh_seconds: float = 5.0,
        local_stats: SystemStatsCollector | None = None,
    ) -> None:
        self._api_url = api_url.rstrip("/")
        self._timeout = timeout_seconds
        self._slow_refresh_seconds = max(1.0, slow_refresh_seconds)
        self._client = httpx.Client(base_url=self._api_url, timeout=timeout_seconds)
        self._local_stats = local_stats or SystemStatsCollector()
        self._last_slow_mono: float = 0.0
        self._cached_board: dict[str, Any] | None = None
        self._cached_dashboard: dict[str, Any] | None = None
        self._cached_runs: list[dict[str, Any]] = []

    def close(self) -> None:
        self._client.close()

    def _get_json(self, path: str) -> Any | None:
        try:
            resp = self._client.get(path)
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:  # noqa: BLE001
            logger.debug("HUD HTTP GET %s failed: %s", path, exc)
        return None

    def collect(self) -> HudSnapshot:
        overview = self._get_json("/api/overview")
        factory_online = isinstance(overview, dict)

        system_stats = self._get_json("/api/system/stats") if factory_online else None
        if not isinstance(system_stats, dict):
            system_stats = self._local_stats.collect(min_interval_seconds=0.8)

        now_mono = time.monotonic()
        if factory_online and (
            self._cached_board is None
            or (now_mono - self._last_slow_mono) >= self._slow_refresh_seconds
        ):
            self._last_slow_mono = now_mono
            board = self._get_json("/api/board")
            if isinstance(board, dict):
                self._cached_board = board
            dash = self._get_json("/api/dashboard?scope=repo&days=30")
            if isinstance(dash, dict):
                self._cached_dashboard = dash
            runs = self._get_json("/api/runs?limit=5")
            if isinstance(runs, dict) and isinstance(runs.get("runs"), list):
                self._cached_runs = runs["runs"]
            elif isinstance(runs, list):
                self._cached_runs = runs

        return snapshot_from_payloads(
            source_mode="http",
            overview=overview if factory_online else None,
            board=self._cached_board if factory_online else None,
            dashboard=self._cached_dashboard if factory_online else None,
            system_stats=system_stats,
            recent_runs=self._cached_runs if factory_online else None,
            factory_online=factory_online,
        )


class LocalHudCollector:
    """Standalone collector reading host sensors + local SQLite AuditStore directly."""

    def __init__(
        self,
        config: FactoryConfig | None = None,
        *,
        audit: AuditStore | None = None,
        local_stats: SystemStatsCollector | None = None,
    ) -> None:
        self._config = config
        self._audit = audit or (
            AuditStore(
                db_path=config.audit_db_path,
                artifacts_dir=config.audit_artifacts_dir,
            )
            if config is not None
            else None
        )
        self._local_stats = local_stats or SystemStatsCollector()

    def collect(self) -> HudSnapshot:
        sys_stats = self._local_stats.collect(min_interval_seconds=0.8)
        target_repo = self._config.target_repo if self._config is not None else ""
        active_profile = self._config.active_profile if self._config is not None else "local"

        recent_runs_dicts: list[dict[str, Any]] = []
        health_payload: dict[str, Any] = {"status": "healthy", "summary": "", "alerts": []}
        delivered = 0
        avg_tps = 0.0
        total_cost = 0.0

        if self._audit is not None:
            try:
                runs = self._audit.list_runs(limit=25, target_repo=target_repo or None)
                recent_runs_dicts = [r.model_dump() for r in runs[:5]]
                health = analyze_factory_health(runs)
                health_payload = health.model_dump()
                delivered = sum(
                    1
                    for r in runs
                    if r.final_status.value in {"ready_for_merge", "done", "merged"}
                )
                tps_vals = [
                    r.throughput.avg_tokens_per_second
                    for r in runs
                    if r.throughput.avg_tokens_per_second > 0
                ]
                if tps_vals:
                    avg_tps = sum(tps_vals) / len(tps_vals)
                total_cost = sum(r.usage.estimated_cost_usd for r in runs)
            except Exception as exc:  # noqa: BLE001
                logger.debug("HUD local AuditStore read failed: %s", exc)

        overview = {
            "target_repo": target_repo,
            "active_profile": active_profile,
            "factory_health": health_payload,
            "runtime": {
                "worker_state": "idle",
                "active_runs": [],
                "daemon": {"running": False},
                "pause": {"paused": False},
            },
        }
        dashboard = {
            "delivery": {
                "delivered_stories": delivered,
                "avg_tokens_per_second": avg_tps,
            },
            "cost_comparison": {
                "actual_total_cost_usd": total_cost,
            },
        }
        return snapshot_from_payloads(
            source_mode="local",
            overview=overview,
            dashboard=dashboard,
            system_stats=sys_stats,
            recent_runs=recent_runs_dicts,
            factory_online=True,
        )
