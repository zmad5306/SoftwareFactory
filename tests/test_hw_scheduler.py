"""Tests for hardware-aware rolling-average and stage-aware concurrency admission."""

from __future__ import annotations

from vibefab.config import ParallelExecutionConfig
from vibefab.hw_scheduler import (
    ActiveWorkerSnapshot,
    HardwareAdmissionController,
    classify_worker_is_local_llm,
)


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_rolling_window_average_ignores_brief_point_in_time_gpu_dips() -> None:
    clock = FakeClock(100.0)
    cfg = ParallelExecutionConfig(
        enabled=True,
        max_parallel_issues=4,
        max_local_llm_workers=2,
        gpu_util_high_watermark_pct=80.0,
        gpu_vram_high_watermark_pct=85.0,
        cpu_util_high_watermark_pct=85.0,
        ram_util_high_watermark_pct=85.0,
        telemetry_window_seconds=30.0,
        spawn_cooldown_seconds=20.0,
    )
    ctrl = HardwareAdmissionController(cfg, clock=clock)

    # Sustained high GPU load (95%) across 9 samples, then a brief 0% dip between LLM calls
    for _ in range(9):
        ctrl.record_sample(gpu_util_pct=95.0, gpu_vram_pct=60.0, cpu_pct=30.0, ram_pct=45.0)
        clock.advance(2.5)
    ctrl.record_sample(gpu_util_pct=0.0, gpu_vram_pct=60.0, cpu_pct=30.0, ram_pct=45.0)

    workers = [ActiveWorkerSnapshot(run_id="r1", issue_number=1, current_stage="build")]
    decision = ctrl.evaluate(workers)
    # Rolling 30s avg is 85.5% > 80%, so local LLM admission MUST be blocked despite 0% instantaneous dip
    assert decision.admit_local is False
    assert decision.admit_non_gpu is True
    assert decision.bottleneck == "gpu_util"
    assert decision.rolling_gpu_pct is not None and decision.rolling_gpu_pct > 80.0


def test_post_dispatch_samples_are_prioritized_over_stale_pre_spawn_idle() -> None:
    clock = FakeClock(100.0)
    cfg = ParallelExecutionConfig(
        enabled=True,
        max_parallel_issues=4,
        max_local_llm_workers=2,
        gpu_util_high_watermark_pct=80.0,
        telemetry_window_seconds=30.0,
        spawn_cooldown_seconds=10.0,
    )
    ctrl = HardwareAdmissionController(cfg, clock=clock)

    # 8 pre-spawn idle samples (0% GPU)
    for _ in range(8):
        ctrl.record_sample(gpu_util_pct=0.0, gpu_vram_pct=15.0, cpu_pct=10.0, ram_pct=30.0)
        clock.advance(1.0)

    # Spawn a local worker at t=108
    ctrl.record_dispatch(is_local_llm=True)

    # Advance past cooldown and record 3 post-spawn high-GPU samples (92%)
    clock.advance(4.0)
    ctrl.record_sample(gpu_util_pct=92.0, gpu_vram_pct=60.0, cpu_pct=35.0, ram_pct=40.0)
    clock.advance(4.0)
    ctrl.record_sample(gpu_util_pct=92.0, gpu_vram_pct=60.0, cpu_pct=35.0, ram_pct=40.0)
    clock.advance(4.0)
    ctrl.record_sample(gpu_util_pct=92.0, gpu_vram_pct=60.0, cpu_pct=35.0, ram_pct=40.0)

    workers = [ActiveWorkerSnapshot(run_id="r1", issue_number=1, current_stage="build")]
    decision = ctrl.evaluate(workers)
    # Must evaluate post-dispatch rolling avg (92%) rather than diluted 0%+92% window average (~25%)
    assert decision.admit_local is False
    assert decision.bottleneck == "gpu_util"
    assert decision.rolling_gpu_pct is not None and decision.rolling_gpu_pct >= 90.0


def test_memory_gates_use_recent_peak_and_block_vram_or_ram_spikes_immediately() -> None:
    clock = FakeClock(200.0)
    cfg = ParallelExecutionConfig(
        enabled=True,
        max_parallel_issues=4,
        max_local_llm_workers=2,
        gpu_vram_high_watermark_pct=85.0,
        ram_util_high_watermark_pct=85.0,
    )
    ctrl = HardwareAdmissionController(cfg, clock=clock)

    # Low GPU compute but VRAM hits 90% on a recent sample
    ctrl.record_sample(gpu_util_pct=20.0, gpu_vram_pct=40.0, cpu_pct=20.0, ram_pct=40.0)
    clock.advance(2.0)
    ctrl.record_sample(gpu_util_pct=20.0, gpu_vram_pct=90.0, cpu_pct=20.0, ram_pct=40.0)
    clock.advance(2.0)
    ctrl.record_sample(gpu_util_pct=20.0, gpu_vram_pct=65.0, cpu_pct=20.0, ram_pct=40.0)

    decision = ctrl.evaluate([])
    assert decision.admit_local is False
    assert decision.admit_non_gpu is True
    assert decision.bottleneck == "vram"

    # RAM spike above 85% blocks BOTH local and non-GPU work
    clock.advance(2.0)
    ctrl.record_sample(gpu_util_pct=20.0, gpu_vram_pct=50.0, cpu_pct=20.0, ram_pct=91.0)
    decision_ram = ctrl.evaluate([])
    assert decision_ram.admit_local is False
    assert decision_ram.admit_non_gpu is False
    assert decision_ram.bottleneck == "ram"


def test_stage_aware_local_llm_cap_allows_non_gpu_overlap_and_releases_slot_on_merge() -> None:
    clock = FakeClock(300.0)
    cfg = ParallelExecutionConfig(
        enabled=True,
        max_parallel_issues=4,
        max_local_llm_workers=2,
    )
    ctrl = HardwareAdmissionController(cfg, clock=clock)
    ctrl.record_sample(gpu_util_pct=45.0, gpu_vram_pct=50.0, cpu_pct=30.0, ram_pct=40.0)

    # Two local-LLM workers hit max_local_llm_workers=2 -> local blocked, non-GPU still admitted
    two_local = [
        ActiveWorkerSnapshot(run_id="r1", issue_number=1, current_stage="build", active_tier="local"),
        ActiveWorkerSnapshot(run_id="r2", issue_number=2, current_stage="review", active_tier="local"),
    ]
    d1 = ctrl.evaluate(two_local)
    assert d1.admit_local is False
    assert d1.admit_non_gpu is True
    assert d1.available_local_slots == 0
    assert d1.available_slots == 2
    assert d1.bottleneck == "local_llm_slots"

    # Once worker #2 transitions to Frontier merge stage, it frees a local-LLM slot!
    assert classify_worker_is_local_llm("merge", "frontier") is False
    assert classify_worker_is_local_llm("qa", "deterministic") is False
    one_local_one_merge = [
        ActiveWorkerSnapshot(run_id="r1", issue_number=1, current_stage="build", active_tier="local"),
        ActiveWorkerSnapshot(run_id="r2", issue_number=2, current_stage="merge", active_tier="frontier"),
    ]
    d2 = ctrl.evaluate(one_local_one_merge)
    assert d2.admit_local is True
    assert d2.available_local_slots == 1
    assert d2.available_slots == 2


def test_spawn_cooldown_and_fast_ramp_when_gpu_is_mostly_idle() -> None:
    clock = FakeClock(500.0)
    cfg = ParallelExecutionConfig(
        enabled=True,
        max_parallel_issues=4,
        max_local_llm_workers=2,
        gpu_util_low_watermark_pct=55.0,
        spawn_cooldown_seconds=20.0,
    )
    ctrl = HardwareAdmissionController(cfg, clock=clock)
    ctrl.record_sample(gpu_util_pct=20.0, gpu_vram_pct=30.0, cpu_pct=15.0, ram_pct=35.0)
    ctrl.record_dispatch(is_local_llm=True)

    # With 1 active local worker, full 20s cooldown applies
    one_local = [ActiveWorkerSnapshot(run_id="r1", issue_number=1, current_stage="build")]
    clock.advance(10.0)
    ctrl.record_sample(gpu_util_pct=40.0, gpu_vram_pct=35.0, cpu_pct=20.0, ram_pct=35.0)
    d_wait = ctrl.evaluate(one_local)
    assert d_wait.admit_local is False
    assert d_wait.bottleneck == "cooldown"
    assert d_wait.cooldown_remaining_seconds > 0

    # After 20s total elapsed, cooldown clears and local work is admitted
    clock.advance(11.0)
    ctrl.record_sample(gpu_util_pct=40.0, gpu_vram_pct=35.0, cpu_pct=20.0, ram_pct=35.0)
    d_ready = ctrl.evaluate(one_local)
    assert d_ready.admit_local is True

    # Fast ramp: when 0 local workers are active and rolling GPU <= 55%, shortened 8s cooldown applies
    ctrl.record_dispatch(is_local_llm=True)
    clock.advance(9.0)
    ctrl.record_sample(gpu_util_pct=20.0, gpu_vram_pct=30.0, cpu_pct=15.0, ram_pct=35.0)
    d_fast = ctrl.evaluate([])
    assert d_fast.admit_local is True


def test_cpu_only_host_fallback_and_disabled_serial_mode() -> None:
    clock = FakeClock(700.0)
    cfg = ParallelExecutionConfig(
        enabled=True,
        max_parallel_issues=3,
        max_local_llm_workers=2,
        cpu_util_high_watermark_pct=85.0,
    )
    ctrl = HardwareAdmissionController(cfg, clock=clock)
    # No GPU fields present (CPU-only host)
    ctrl.record_sample(gpu_util_pct=None, gpu_vram_pct=None, cpu_pct=40.0, ram_pct=50.0)
    d_ok = ctrl.evaluate([])
    assert d_ok.has_gpu is False
    assert d_ok.admit_local is True

    # High CPU blocks admission on CPU-only host
    clock.advance(40.0)
    ctrl.record_sample(gpu_util_pct=None, gpu_vram_pct=None, cpu_pct=92.0, ram_pct=50.0)
    d_cpu = ctrl.evaluate([])
    assert d_cpu.admit_local is False
    assert d_cpu.admit_non_gpu is False
    assert d_cpu.bottleneck == "cpu"

    # Serial mode (enabled=False) caps concurrency at 1
    ctrl.update_config(ParallelExecutionConfig(enabled=False, max_parallel_issues=4))
    d_serial = ctrl.evaluate([ActiveWorkerSnapshot(run_id="r1", issue_number=1)])
    assert d_serial.max_parallel_issues == 1
    assert d_serial.admit_local is False
    assert d_serial.admit_non_gpu is False
    assert d_serial.bottleneck == "disabled"


def test_extract_sample_reads_system_stats_memory_usage_percent() -> None:
    from vibefab.hw_scheduler import _extract_sample_from_stats

    # SystemStatsCollector emits `memory.usage_percent` (and legacy callers may emit `memory.percent`)
    s_live = _extract_sample_from_stats(
        {
            "cpu": {"usage_percent": 31.5},
            "memory": {"usage_percent": 89.2},
            "gpus": [{"utilization_percent": 40.0, "vram_percent": 73.4}],
        },
        timestamp_mono=10.0,
    )
    assert s_live.cpu_pct == 31.5
    assert s_live.ram_pct == 89.2
    assert s_live.gpu_util_pct == 40.0
    assert s_live.gpu_vram_pct == 73.4

    s_legacy = _extract_sample_from_stats(
        {"cpu": {"usage_percent": 10.0}, "memory": {"percent": 42.0}, "gpus": []},
        timestamp_mono=12.0,
    )
    assert s_legacy.ram_pct == 42.0

    # End-to-end admission gate must block when live SystemStatsCollector reports RAM >= watermark
    class _FakeCollector:
        def collect(self, force: bool = False) -> dict[str, object]:
            del force
            return {
                "cpu": {"usage_percent": 20.0},
                "memory": {"usage_percent": 91.0},
                "gpus": [{"utilization_percent": 10.0, "vram_percent": 50.0}],
            }

    ctrl = HardwareAdmissionController(
        ParallelExecutionConfig(enabled=True, ram_high_watermark_pct=85.0),
        stats_collector=_FakeCollector(),
        clock=FakeClock(50.0),
    )
    decision = ctrl.evaluate([])
    assert decision.ram_pct == 91.0
    assert decision.admit_local is False
    assert decision.admit_non_gpu is False
    assert decision.bottleneck == "ram"
