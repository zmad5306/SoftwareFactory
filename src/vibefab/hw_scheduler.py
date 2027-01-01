"""Hardware-aware and stage-aware concurrency admission controller.

Uses continuous time-windowed rolling averages for compute metrics (GPU compute %
and CPU %) so brief 0% dips between LLM calls or during git/pytest/API waits never
cause over-scheduling, while evaluating memory capacity metrics (GPU VRAM % and
host RAM %) via recent peak/current readings to prevent OOM.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

from vibefab.config import ParallelExecutionConfig

logger = logging.getLogger(__name__)

BottleneckKind = Literal[
    "disabled",
    "max_parallel",
    "local_llm_slots",
    "gpu_util",
    "vram",
    "cpu",
    "ram",
    "cooldown",
]

_NON_GPU_STAGES = frozenset(
    {
        "qa",
        "publish",
        "merge",
        "rescope",
        "block_resolver",
        "parent_accept",
        "fallback_unblock",
        "done",
        "blocked",
        "needs_human",
        "cancelled",
    }
)


def classify_worker_is_local_llm(stage: str | None, active_tier: str | None = None) -> bool:
    """Return True if an active run is currently consuming (or about to consume) local GPU/LLM."""
    tier_norm = (active_tier or "").strip().lower()
    if tier_norm in {"frontier", "deterministic"}:
        return False
    stage_norm = (stage or "").strip().lower()
    return stage_norm not in _NON_GPU_STAGES


@dataclass(frozen=True)
class ActiveWorkerSnapshot:
    """Lightweight view of one currently executing issue worker."""

    run_id: str
    issue_number: int
    current_stage: str = "starting"
    active_tier: str | None = None

    @property
    def is_local_llm(self) -> bool:
        return classify_worker_is_local_llm(self.current_stage, self.active_tier)


@dataclass(frozen=True)
class TelemetrySample:
    """Single timestamped host/GPU utilization sample."""

    timestamp_mono: float
    gpu_util_pct: float | None
    gpu_vram_pct: float | None
    cpu_pct: float | None
    ram_pct: float | None


class SchedulerDecision(BaseModel):
    """Structured admission decision emitted by `HardwareAdmissionController`."""

    admit_local: bool
    admit_non_gpu: bool
    available_slots: int
    available_local_slots: int
    bottleneck: BottleneckKind | None = None
    reason: str = ""
    rolling_gpu_pct: float | None = None
    gpu_vram_pct: float | None = None
    rolling_cpu_pct: float | None = None
    ram_pct: float | None = None
    sample_count: int = 0
    window_seconds: float = 30.0
    active_runs: int = 0
    active_local_llm_workers: int = 0
    max_parallel_issues: int = 1
    max_local_llm_workers: int = 1
    cooldown_remaining_seconds: float = 0.0
    has_gpu: bool = False


def _extract_sample_from_stats(stats: dict[str, Any], timestamp_mono: float) -> TelemetrySample:
    """Extract normalized compute and memory percentages from a `SystemStatsCollector` snapshot."""
    cpu_raw = stats.get("cpu")
    cpu_obj: dict[str, Any] = cpu_raw if isinstance(cpu_raw, dict) else {}
    mem_raw = stats.get("memory")
    mem_obj: dict[str, Any] = mem_raw if isinstance(mem_raw, dict) else {}
    gpus_val = stats.get("gpus")
    gpus_raw: list[Any] = gpus_val if isinstance(gpus_val, list) else []

    cpu_pct_raw = cpu_obj.get("usage_percent")
    cpu_pct = float(cpu_pct_raw) if isinstance(cpu_pct_raw, (int, float)) else None

    ram_pct_raw = mem_obj.get("usage_percent")
    if not isinstance(ram_pct_raw, (int, float)):
        ram_pct_raw = mem_obj.get("percent")
    ram_pct = float(ram_pct_raw) if isinstance(ram_pct_raw, (int, float)) else None

    gpu_utils: list[float] = []
    gpu_vrams: list[float] = []
    for gpu in gpus_raw:
        if not isinstance(gpu, dict):
            continue
        util = gpu.get("utilization_percent")
        if isinstance(util, (int, float)):
            gpu_utils.append(float(util))
        vram = gpu.get("vram_percent")
        if isinstance(vram, (int, float)):
            gpu_vrams.append(float(vram))
        else:
            used = gpu.get("memory_used_mb")
            total = gpu.get("memory_total_mb")
            if isinstance(used, (int, float)) and isinstance(total, (int, float)) and total > 0:
                gpu_vrams.append(round((float(used) / float(total)) * 100.0, 1))

    return TelemetrySample(
        timestamp_mono=timestamp_mono,
        gpu_util_pct=max(gpu_utils) if gpu_utils else None,
        gpu_vram_pct=max(gpu_vrams) if gpu_vrams else None,
        cpu_pct=cpu_pct,
        ram_pct=ram_pct,
    )


class HardwareAdmissionController:
    """Evaluates whether local hardware has headroom to schedule additional parallel issues."""

    def __init__(
        self,
        config: ParallelExecutionConfig | None = None,
        *,
        stats_collector: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config or ParallelExecutionConfig()
        self._stats_collector = stats_collector
        self._clock = clock
        self._lock = threading.RLock()
        self._samples: deque[TelemetrySample] = deque(maxlen=240)
        self._last_local_dispatch_mono: float | None = None
        self._last_non_gpu_dispatch_mono: float | None = None
        self._sampler_stop = threading.Event()
        self._sampler_thread: threading.Thread | None = None

    @property
    def config(self) -> ParallelExecutionConfig:
        with self._lock:
            return self._config

    def update_config(self, config: ParallelExecutionConfig) -> None:
        with self._lock:
            self._config = config

    def record_snapshot(self, stats: dict[str, Any]) -> TelemetrySample:
        """Ingest a `SystemStatsCollector` snapshot into the time-windowed ring buffer."""
        now = self._clock()
        sample = _extract_sample_from_stats(stats, now)
        with self._lock:
            self._samples.append(sample)
            self._prune_old_samples_unlocked(now)
        return sample

    def record_sample(
        self,
        *,
        gpu_util_pct: float | None = None,
        gpu_vram_pct: float | None = None,
        cpu_pct: float | None = None,
        ram_pct: float | None = None,
        timestamp_mono: float | None = None,
    ) -> TelemetrySample:
        """Directly push a telemetry sample (primarily for deterministic testing)."""
        now = self._clock() if timestamp_mono is None else timestamp_mono
        sample = TelemetrySample(
            timestamp_mono=now,
            gpu_util_pct=gpu_util_pct,
            gpu_vram_pct=gpu_vram_pct,
            cpu_pct=cpu_pct,
            ram_pct=ram_pct,
        )
        with self._lock:
            self._samples.append(sample)
            self._prune_old_samples_unlocked(now)
        return sample

    def sample_now(self) -> TelemetrySample | None:
        """Collect one live telemetry snapshot if a `stats_collector` is attached."""
        collector = self._stats_collector
        if collector is None:
            return None
        try:
            stats = collector.collect(force=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("HardwareAdmissionController live sample failed: %s", exc)
            return None
        if isinstance(stats, dict):
            return self.record_snapshot(stats)
        return None

    def start_sampling(self) -> None:
        """Start background telemetry polling (safe to call repeatedly)."""
        if self._stats_collector is None:
            return
        with self._lock:
            if self._sampler_thread is not None and self._sampler_thread.is_alive():
                return
            self._sampler_stop.clear()
            thread = threading.Thread(
                target=self._sampler_loop,
                name="vibefab-hw-telemetry",
                daemon=True,
            )
            self._sampler_thread = thread
            thread.start()

    def stop_sampling(self) -> None:
        """Stop background telemetry polling cleanly."""
        self._sampler_stop.set()
        with self._lock:
            thread = self._sampler_thread
            self._sampler_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)

    def _sampler_loop(self) -> None:
        # Take an immediate baseline sample on start.
        self.sample_now()
        while not self._sampler_stop.is_set():
            interval = max(0.5, float(self.config.telemetry_sample_interval_seconds))
            if self._sampler_stop.wait(interval):
                return
            self.sample_now()

    def record_dispatch(self, *, is_local_llm: bool = True) -> None:
        """Record that a worker was just dispatched so spawn cooldown can be enforced."""
        now = self._clock()
        with self._lock:
            if is_local_llm:
                self._last_local_dispatch_mono = now
            else:
                self._last_non_gpu_dispatch_mono = now

    def _prune_old_samples_unlocked(self, now: float) -> None:
        max_age = max(60.0, float(self._config.telemetry_window_seconds) * 2.0)
        cutoff = now - max_age
        while self._samples and self._samples[0].timestamp_mono < cutoff:
            self._samples.popleft()

    def _aggregate_metrics_unlocked(
        self,
        now: float,
    ) -> tuple[float | None, float | None, float | None, float | None, int, bool]:
        """Compute rolling averages for compute metrics and recent peak for memory metrics."""
        window_secs = float(self._config.telemetry_window_seconds)
        window_cutoff = now - window_secs
        window_samples = [s for s in self._samples if s.timestamp_mono >= window_cutoff]
        if not window_samples:
            return None, None, None, None, 0, False

        # For compute metrics (GPU % and CPU %), prefer post-dispatch samples once >=2 have
        # accumulated after the latest local-LLM spawn so pre-launch 0% idle readings don't
        # artificially drag down the average for a newly spawned worker.
        compute_samples = window_samples
        if self._last_local_dispatch_mono is not None:
            post_spawn = [
                s for s in window_samples if s.timestamp_mono > self._last_local_dispatch_mono
            ]
            if len(post_spawn) >= 2:
                compute_samples = post_spawn

        gpu_vals = [s.gpu_util_pct for s in compute_samples if s.gpu_util_pct is not None]
        cpu_vals = [s.cpu_pct for s in compute_samples if s.cpu_pct is not None]

        # For memory capacity (VRAM % and RAM %), use recent peak (last 10s or latest sample)
        # so memory pressure is never averaged away into an OOM.
        peak_cutoff = now - min(window_secs, 10.0)
        recent_samples = [s for s in window_samples if s.timestamp_mono >= peak_cutoff]
        if not recent_samples:
            recent_samples = [window_samples[-1]]

        vram_vals = [s.gpu_vram_pct for s in recent_samples if s.gpu_vram_pct is not None]
        ram_vals = [s.ram_pct for s in recent_samples if s.ram_pct is not None]

        rolling_gpu = round(sum(gpu_vals) / len(gpu_vals), 1) if gpu_vals else None
        rolling_cpu = round(sum(cpu_vals) / len(cpu_vals), 1) if cpu_vals else None
        peak_vram = round(max(vram_vals), 1) if vram_vals else None
        peak_ram = round(max(ram_vals), 1) if ram_vals else None
        has_gpu = bool(gpu_vals or vram_vals)

        return rolling_gpu, peak_vram, rolling_cpu, peak_ram, len(compute_samples), has_gpu

    def evaluate(
        self,
        active_workers: Sequence[ActiveWorkerSnapshot] = (),
        *,
        sample_if_empty: bool = True,
    ) -> SchedulerDecision:
        """Evaluate current hardware headroom and stage-aware slot availability."""
        now = self._clock()
        with self._lock:
            has_recent_sample = any(
                (now - s.timestamp_mono) <= self._config.telemetry_window_seconds
                for s in self._samples
            )
        if sample_if_empty and not has_recent_sample and self._stats_collector is not None:
            self.sample_now()
            now = self._clock()

        with self._lock:
            cfg = self._config
            max_parallel = cfg.effective_max_parallel
            max_local = min(cfg.max_local_llm_workers, max_parallel) if cfg.enabled else 1
            active_count = len(active_workers)
            active_local = sum(1 for w in active_workers if w.is_local_llm)
            (
                rolling_gpu,
                peak_vram,
                rolling_cpu,
                peak_ram,
                sample_count,
                has_gpu,
            ) = self._aggregate_metrics_unlocked(now)

            available_total = max(0, max_parallel - active_count)
            available_local = max(0, min(available_total, max_local - active_local))

            base_kwargs: dict[str, Any] = {
                "rolling_gpu_pct": rolling_gpu,
                "gpu_vram_pct": peak_vram,
                "rolling_cpu_pct": rolling_cpu,
                "ram_pct": peak_ram,
                "sample_count": sample_count,
                "window_seconds": float(cfg.telemetry_window_seconds),
                "active_runs": active_count,
                "active_local_llm_workers": active_local,
                "max_parallel_issues": max_parallel,
                "max_local_llm_workers": max_local,
                "has_gpu": has_gpu,
            }

            if not cfg.enabled and active_count >= 1:
                return SchedulerDecision(
                    admit_local=False,
                    admit_non_gpu=False,
                    available_slots=0,
                    available_local_slots=0,
                    bottleneck="disabled",
                    reason="Parallel execution disabled (serial mode: 1 active run).",
                    **base_kwargs,
                )

            if available_total <= 0:
                return SchedulerDecision(
                    admit_local=False,
                    admit_non_gpu=False,
                    available_slots=0,
                    available_local_slots=0,
                    bottleneck="max_parallel",
                    reason=f"At concurrency cap ({active_count}/{max_parallel} active).",
                    **base_kwargs,
                )

            # Host CPU and RAM apply to both local-LLM and non-GPU workers (tests, git, Docker).
            if rolling_cpu is not None and rolling_cpu >= cfg.cpu_high_watermark_pct:
                return SchedulerDecision(
                    admit_local=False,
                    admit_non_gpu=False,
                    available_slots=0,
                    available_local_slots=0,
                    bottleneck="cpu",
                    reason=(
                        f"CPU {cfg.telemetry_window_seconds:.0f}s avg {rolling_cpu:.0f}% "
                        f"≥ {cfg.cpu_high_watermark_pct:.0f}% threshold."
                    ),
                    **base_kwargs,
                )

            if peak_ram is not None and peak_ram >= cfg.ram_high_watermark_pct:
                return SchedulerDecision(
                    admit_local=False,
                    admit_non_gpu=False,
                    available_slots=0,
                    available_local_slots=0,
                    bottleneck="ram",
                    reason=(
                        f"Host RAM {peak_ram:.0f}% ≥ {cfg.ram_high_watermark_pct:.0f}% threshold."
                    ),
                    **base_kwargs,
                )

            # Evaluate non-GPU admission (Frontier Merge/Rescope). Only a light 1.5s spacing.
            admit_non_gpu = available_total > 0
            if self._last_non_gpu_dispatch_mono is not None and active_count > 0:
                elapsed_ng = now - self._last_non_gpu_dispatch_mono
                if elapsed_ng < 1.5:
                    admit_non_gpu = False

            # Now evaluate local-LLM admission (stage cap, VRAM, rolling GPU compute, cooldown).
            if available_local <= 0:
                return SchedulerDecision(
                    admit_local=False,
                    admit_non_gpu=admit_non_gpu,
                    available_slots=available_total if admit_non_gpu else 0,
                    available_local_slots=0,
                    bottleneck="local_llm_slots",
                    reason=(
                        f"Local LLM slots full ({active_local}/{max_local}); "
                        + (
                            "non-GPU stages (Merge/Rescope) still eligible."
                            if admit_non_gpu
                            else "waiting for slot."
                        )
                    ),
                    **base_kwargs,
                )

            if peak_vram is not None and peak_vram >= cfg.gpu_vram_high_watermark_pct:
                return SchedulerDecision(
                    admit_local=False,
                    admit_non_gpu=admit_non_gpu,
                    available_slots=available_total if admit_non_gpu else 0,
                    available_local_slots=0,
                    bottleneck="vram",
                    reason=(
                        f"GPU VRAM {peak_vram:.0f}% ≥ {cfg.gpu_vram_high_watermark_pct:.0f}% "
                        "threshold."
                    ),
                    **base_kwargs,
                )

            if rolling_gpu is not None and rolling_gpu >= cfg.gpu_util_high_watermark_pct:
                return SchedulerDecision(
                    admit_local=False,
                    admit_non_gpu=admit_non_gpu,
                    available_slots=available_total if admit_non_gpu else 0,
                    available_local_slots=0,
                    bottleneck="gpu_util",
                    reason=(
                        f"GPU {cfg.telemetry_window_seconds:.0f}s avg {rolling_gpu:.0f}% "
                        f"≥ {cfg.gpu_util_high_watermark_pct:.0f}% threshold."
                    ),
                    **base_kwargs,
                )

            # Spawn cooldown after launching a local-LLM worker so telemetry captures its load.
            cooldown_remaining = 0.0
            if (
                active_count > 0
                and self._last_local_dispatch_mono is not None
                and cfg.spawn_cooldown_seconds > 0
            ):
                effective_cooldown = float(cfg.spawn_cooldown_seconds)
                if (
                    rolling_gpu is not None
                    and rolling_gpu <= cfg.gpu_util_low_watermark_pct
                    and active_local == 0
                ):
                    effective_cooldown = min(effective_cooldown, 8.0)
                elapsed = max(0.0, now - self._last_local_dispatch_mono)
                if elapsed < effective_cooldown:
                    cooldown_remaining = round(effective_cooldown - elapsed, 1)
                    return SchedulerDecision(
                        admit_local=False,
                        admit_non_gpu=admit_non_gpu,
                        available_slots=available_total if admit_non_gpu else 0,
                        available_local_slots=0,
                        bottleneck="cooldown",
                        reason=(
                            f"Spawn cooldown ({cooldown_remaining:.0f}s remaining) so active "
                            "worker load settles."
                        ),
                        cooldown_remaining_seconds=cooldown_remaining,
                        **base_kwargs,
                    )

            # When GPU is mostly idle (<= low watermark) and no local worker is active, allow
            # admitting up to `available_local` cleanly; otherwise admit 1 local worker per tick
            # so cooldown lets load settle before admitting the next.
            gpu_mostly_idle = (
                rolling_gpu is not None
                and rolling_gpu <= cfg.gpu_util_low_watermark_pct
                and active_local == 0
            )
            local_batch = available_local if gpu_mostly_idle else min(1, available_local)

            reason_parts = [f"Admitting ({active_count}/{max_parallel} active"]
            if rolling_gpu is not None:
                reason_parts.append(f"GPU {rolling_gpu:.0f}% avg")
            if peak_vram is not None:
                reason_parts.append(f"VRAM {peak_vram:.0f}%")
            reason_text = ", ".join(reason_parts) + ")."

            return SchedulerDecision(
                admit_local=local_batch > 0,
                admit_non_gpu=admit_non_gpu,
                available_slots=available_total,
                available_local_slots=local_batch,
                bottleneck=None,
                reason=reason_text,
                cooldown_remaining_seconds=0.0,
                **base_kwargs,
            )
