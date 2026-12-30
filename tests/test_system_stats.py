"""Tests for live host CPU, memory, thermal, disk, and NVIDIA/AMD GPU telemetry."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import vibefab.ui.system_stats as stats_mod
from vibefab.ui.demo import create_demo_runtime
from vibefab.ui.server import create_app
from vibefab.ui.system_stats import (
    SystemStatsCollector,
    parse_amd_smi_json,
    parse_nvidia_smi_csv,
    parse_proc_meminfo,
    parse_proc_stat_cpu,
    parse_rocm_smi_json,
    read_amd_sysfs_gpus,
    read_linux_cpu_temperature,
)


def test_parse_proc_stat_cpu_and_delta() -> None:
    sample_1 = (
        "cpu  1000 50 500 8000 200 10 40 0 0 0\n"
        "cpu0 500 25 250 4000 100 5 20 0 0 0\n"
    )
    sample_2 = (
        "cpu  1250 50 600 8550 250 10 40 0 0 0\n"
        "cpu0 625 25 300 4275 125 5 20 0 0 0\n"
    )
    t1 = parse_proc_stat_cpu(sample_1)
    t2 = parse_proc_stat_cpu(sample_2)
    assert t1 == (8200, 9800)
    assert t2 == (8800, 10750)
    idle_delta = t2[0] - t1[0]
    total_delta = t2[1] - t1[1]
    pct = round(((total_delta - idle_delta) / total_delta) * 100.0, 1)
    assert pct == 36.8


def test_parse_proc_meminfo_with_and_without_available() -> None:
    meminfo = """\
MemTotal:       32768000 kB
MemFree:         4096000 kB
MemAvailable:   20480000 kB
Buffers:         1024000 kB
Cached:         15360000 kB
SwapTotal:       8192000 kB
SwapFree:        6144000 kB
"""
    parsed = parse_proc_meminfo(meminfo)
    assert parsed is not None
    assert parsed["total_bytes"] == 32768000 * 1024
    assert parsed["available_bytes"] == 20480000 * 1024
    assert parsed["used_bytes"] == (32768000 - 20480000) * 1024
    assert parsed["usage_percent"] == 37.5
    assert parsed["swap_percent"] == 25.0

    # Fallback when MemAvailable is absent (older kernels/containers)
    legacy = """\
MemTotal:       1000000 kB
MemFree:         200000 kB
Buffers:         100000 kB
Cached:          300000 kB
"""
    legacy_parsed = parse_proc_meminfo(legacy)
    assert legacy_parsed is not None
    assert legacy_parsed["available_bytes"] == 600000 * 1024
    assert legacy_parsed["usage_percent"] == 40.0


def test_read_linux_cpu_temperature_prefers_package_hwmon_and_falls_back(tmp_path: Path) -> None:
    hwmon = tmp_path / "hwmon"
    thermal = tmp_path / "thermal"

    # Lower-priority acpitz sensor
    hw0 = hwmon / "hwmon0"
    hw0.mkdir(parents=True)
    (hw0 / "name").write_text("acpitz\n", encoding="utf-8")
    (hw0 / "temp1_input").write_text("41000\n", encoding="utf-8")

    # Higher-priority k10temp with Tctl label
    hw1 = hwmon / "hwmon1"
    hw1.mkdir(parents=True)
    (hw1 / "name").write_text("k10temp\n", encoding="utf-8")
    (hw1 / "temp1_label").write_text("Tctl\n", encoding="utf-8")
    (hw1 / "temp1_input").write_text("62500\n", encoding="utf-8")

    temp, sensor = read_linux_cpu_temperature(hwmon_root=hwmon, thermal_root=thermal)
    assert temp == 62.5
    assert sensor == "k10temp · Tctl"

    # Fallback to thermal_zone when hwmon is empty
    empty_hwmon = tmp_path / "empty_hwmon"
    empty_hwmon.mkdir()
    tz0 = thermal / "thermal_zone0"
    tz0.mkdir(parents=True)
    (tz0 / "type").write_text("x86_pkg_temp\n", encoding="utf-8")
    (tz0 / "temp").write_text("57000\n", encoding="utf-8")

    temp2, sensor2 = read_linux_cpu_temperature(hwmon_root=empty_hwmon, thermal_root=thermal)
    assert temp2 == 57.0
    assert sensor2 == "x86_pkg_temp"


def test_read_linux_cpu_temperature_prefers_tdie_over_offset_tctl_and_pkg_over_acpitz(
    tmp_path: Path,
) -> None:
    # 1. k10temp exposing both Tctl (+20C offset) and Tdie (real die temp) must prefer Tdie
    hwmon_tdie = tmp_path / "hwmon_tdie"
    hw_k10 = hwmon_tdie / "hwmon0"
    hw_k10.mkdir(parents=True)
    (hw_k10 / "name").write_text("k10temp\n", encoding="utf-8")
    (hw_k10 / "temp1_label").write_text("Tctl\n", encoding="utf-8")
    (hw_k10 / "temp1_input").write_text("82500\n", encoding="utf-8")
    (hw_k10 / "temp2_label").write_text("Tdie\n", encoding="utf-8")
    (hw_k10 / "temp2_input").write_text("62500\n", encoding="utf-8")
    (hw_k10 / "temp3_label").write_text("Tccd1\n", encoding="utf-8")
    (hw_k10 / "temp3_input").write_text("60000\n", encoding="utf-8")

    temp, sensor = read_linux_cpu_temperature(
        hwmon_root=hwmon_tdie,
        thermal_root=tmp_path / "no_thermal",
    )
    assert temp == 62.5
    assert sensor == "k10temp · Tdie"

    # 2. x86_pkg_temp in thermal_zone must outrank hwmon acpitz
    hwmon_acpi = tmp_path / "hwmon_acpi"
    hw_acpi = hwmon_acpi / "hwmon0"
    hw_acpi.mkdir(parents=True)
    (hw_acpi / "name").write_text("acpitz\n", encoding="utf-8")
    (hw_acpi / "temp1_input").write_text("27800\n", encoding="utf-8")

    thermal_pkg = tmp_path / "thermal_pkg"
    tz = thermal_pkg / "thermal_zone0"
    tz.mkdir(parents=True)
    (tz / "type").write_text("x86_pkg_temp\n", encoding="utf-8")
    (tz / "temp").write_text("68000\n", encoding="utf-8")

    temp2, sensor2 = read_linux_cpu_temperature(hwmon_root=hwmon_acpi, thermal_root=thermal_pkg)
    assert temp2 == 68.0
    assert sensor2 == "x86_pkg_temp"

    # 3. Super-I/O (nct6799) must reject PCH_CHIP_CPU_MAX_TEMP and prefer PECI/TSI0 over CPUTIN
    hwmon_sio = tmp_path / "hwmon_sio"
    hw_nct = hwmon_sio / "hwmon0"
    hw_nct.mkdir(parents=True)
    (hw_nct / "name").write_text("nct6799\n", encoding="utf-8")
    (hw_nct / "temp1_label").write_text("PCH_CHIP_CPU_MAX_TEMP\n", encoding="utf-8")
    (hw_nct / "temp1_input").write_text("88000\n", encoding="utf-8")
    (hw_nct / "temp2_label").write_text("CPUTIN\n", encoding="utf-8")
    (hw_nct / "temp2_input").write_text("47000\n", encoding="utf-8")
    (hw_nct / "temp3_label").write_text("PECI Agent 0\n", encoding="utf-8")
    (hw_nct / "temp3_input").write_text("59500\n", encoding="utf-8")

    temp3, sensor3 = read_linux_cpu_temperature(
        hwmon_root=hwmon_sio,
        thermal_root=tmp_path / "no_thermal_2",
    )
    assert temp3 == 59.5
    assert sensor3 == "nct6799 · PECI Agent 0"


def test_parse_nvidia_smi_csv_multi_gpu_and_na_fields() -> None:
    stdout = (
        "0, NVIDIA GeForce RTX 4090, 74, 51, 16384, 24576, 66, 312.45, 450.00, 58, 2520\n"
        "1, NVIDIA T4, 12, 4, 2048, 15360, 44, 28.5, [N/A], [Not Supported], 585\n"
    )
    gpus = parse_nvidia_smi_csv(stdout)
    assert len(gpus) == 2

    g0 = gpus[0]
    assert g0["id"] == "nvidia:0"
    assert g0["vendor"] == "nvidia"
    assert g0["source"] == "nvidia-smi"
    assert g0["name"] == "NVIDIA GeForce RTX 4090"
    assert g0["utilization_percent"] == 74.0
    assert g0["memory_utilization_percent"] == 51.0
    assert g0["memory_used_mb"] == 16384.0
    assert g0["memory_total_mb"] == 24576.0
    assert g0["vram_percent"] == 66.7
    assert g0["temperature_c"] == 66.0
    assert g0["temperature_sensor"] == "gpu"
    assert g0["power_draw_w"] == 312.4
    assert g0["power_limit_w"] == 450.0
    assert g0["fan_speed_percent"] == 58.0
    assert g0["clock_mhz"] == 2520.0

    g1 = gpus[1]
    assert g1["id"] == "nvidia:1"
    assert g1["power_limit_w"] is None
    assert g1["fan_speed_percent"] is None
    assert g1["vram_percent"] == 13.3


def test_parse_amd_smi_json_with_static_metadata() -> None:
    static_stdout = json.dumps(
        [
            {
                "gpu": 0,
                "asic": {"market_name": "AMD Radeon RX 7900 XTX"},
                "limit": {"max_power": {"value": 355, "unit": "W"}},
                "vram": {"size": {"value": 24, "unit": "GB"}},
            }
        ]
    )
    metric_stdout = json.dumps(
        {
            "gpu_data": [
                {
                    "gpu": 0,
                    "usage": {
                        "gfx_activity": {"value": 81, "unit": "%"},
                        "umc_activity": {"value": 44, "unit": "%"},
                    },
                    "temperature": {
                        "edge": {"value": 71, "unit": "C"},
                        "hotspot": {"value": 93, "unit": "C"},
                        "mem": {"value": 74, "unit": "C"},
                    },
                    "power": {"socket_power": {"value": 289.5, "unit": "W"}},
                    "mem_usage": {
                        "used_vram": {"value": 12288, "unit": "MB"},
                        "total_vram": {"value": 24576, "unit": "MB"},
                    },
                    "fan": {"usage": {"value": 48, "unit": "%"}},
                    "clock": {"gfx_0": {"clk": {"value": 2380, "unit": "MHz"}}},
                }
            ]
        }
    )

    gpus = parse_amd_smi_json(metric_stdout, static_stdout=static_stdout)
    assert len(gpus) == 1
    g = gpus[0]
    assert g["id"] == "amd:0"
    assert g["vendor"] == "amd"
    assert g["source"] == "amd-smi"
    assert g["name"] == "AMD Radeon RX 7900 XTX"
    assert g["utilization_percent"] == 81.0
    assert g["memory_utilization_percent"] == 44.0
    assert g["memory_used_mb"] == 12288.0
    assert g["memory_total_mb"] == 24576.0
    assert g["vram_percent"] == 50.0
    assert g["temperature_c"] == 93.0
    assert g["temperature_sensor"] == "hotspot"
    assert g["temperature_edge_c"] == 71.0
    assert g["temperature_memory_c"] == 74.0
    assert g["power_draw_w"] == 289.5
    assert g["power_limit_w"] == 355.0
    assert g["fan_speed_percent"] == 48.0
    assert g["clock_mhz"] == 2380.0

    # Fallback to edge when hotspot is unavailable or invalid (e.g. N/A or 0)
    fallback_metric = json.dumps(
        {
            "gpu_data": [
                {
                    "gpu": 0,
                    "temperature": {
                        "edge": {"value": 63, "unit": "C"},
                        "hotspot": {"value": 0, "unit": "C"},
                        "mem": "N/A",
                    },
                }
            ]
        }
    )
    fallback_gpus = parse_amd_smi_json(fallback_metric)
    assert len(fallback_gpus) == 1
    assert fallback_gpus[0]["temperature_c"] == 63.0
    assert fallback_gpus[0]["temperature_sensor"] == "edge"
    assert fallback_gpus[0]["temperature_edge_c"] == 63.0
    assert fallback_gpus[0]["temperature_memory_c"] is None


def test_parse_rocm_smi_json() -> None:
    stdout = json.dumps(
        {
            "card0": {
                "Card series": "AMD Instinct MI250X",
                "GPU use (%)": "67",
                "Temperature (Sensor edge) (C)": "54.0",
                "VRAM Total Memory (B)": str(64 * 1024 * 1024 * 1024),
                "VRAM Total Used Memory (B)": str(32 * 1024 * 1024 * 1024),
                "Average Graphics Package Power (W)": "215.5",
                "Max Graphics Package Power (W)": "500.0",
                "Fan speed (%)": "N/A",
                "sclk clock speed:": "(1700Mhz)",
            }
        }
    )
    gpus = parse_rocm_smi_json(stdout)
    assert len(gpus) == 1
    g = gpus[0]
    assert g["id"] == "amd:0"
    assert g["source"] == "rocm-smi"
    assert g["name"] == "AMD Instinct MI250X"
    assert g["utilization_percent"] == 67.0
    assert g["temperature_c"] == 54.0
    assert g["temperature_sensor"] == "edge"
    assert g["temperature_edge_c"] == 54.0
    assert g["vram_percent"] == 50.0
    assert g["power_draw_w"] == 215.5
    assert g["power_limit_w"] == 500.0
    assert g["fan_speed_percent"] is None
    assert g["clock_mhz"] == 1700.0

    # When both edge and junction are present, prefer junction (hotspot)
    with_junction = json.dumps(
        {
            "card0": {
                "Card series": "AMD Radeon AI PRO R9700",
                "Temperature (Sensor edge) (C)": "71.0",
                "Temperature (Sensor junction) (C)": "93.0",
                "Temperature (Sensor memory) (C)": "74.0",
            }
        }
    )
    gpus_j = parse_rocm_smi_json(with_junction)
    assert len(gpus_j) == 1
    assert gpus_j[0]["temperature_c"] == 93.0
    assert gpus_j[0]["temperature_sensor"] == "junction"
    assert gpus_j[0]["temperature_edge_c"] == 71.0
    assert gpus_j[0]["temperature_memory_c"] == 74.0


def test_read_amd_sysfs_gpus(tmp_path: Path) -> None:
    drm = tmp_path / "drm"
    # Non-AMD card should be ignored
    intel_dev = drm / "card0" / "device"
    intel_dev.mkdir(parents=True)
    (intel_dev / "vendor").write_text("0x8086\n", encoding="utf-8")

    # AMD card with unlabeled temp1_input (fallback)
    amd_dev = drm / "card1" / "device"
    hw = amd_dev / "hwmon" / "hwmon3"
    hw.mkdir(parents=True)
    (amd_dev / "vendor").write_text("0x1002\n", encoding="utf-8")
    (amd_dev / "product_name").write_text("AMD Radeon RX 7800 XT\n", encoding="utf-8")
    (amd_dev / "gpu_busy_percent").write_text("45\n", encoding="utf-8")
    (amd_dev / "mem_info_vram_used").write_text(str(8 * 1024 * 1024 * 1024), encoding="utf-8")
    (amd_dev / "mem_info_vram_total").write_text(str(16 * 1024 * 1024 * 1024), encoding="utf-8")
    (hw / "temp1_input").write_text("58000\n", encoding="utf-8")
    (hw / "power1_average").write_text("142000000\n", encoding="utf-8")
    (hw / "power1_cap").write_text("263000000\n", encoding="utf-8")
    (hw / "pwm1").write_text("128\n", encoding="utf-8")
    (hw / "pwm1_max").write_text("255\n", encoding="utf-8")
    (hw / "freq1_input").write_text("2124000000\n", encoding="utf-8")

    # AMD card with labeled edge, junction, and mem sensors must prefer junction
    amd_dev2 = drm / "card2" / "device"
    hw2 = amd_dev2 / "hwmon" / "hwmon4"
    hw2.mkdir(parents=True)
    (amd_dev2 / "vendor").write_text("0x1002\n", encoding="utf-8")
    (amd_dev2 / "product_name").write_text("AMD Radeon AI PRO R9700\n", encoding="utf-8")
    (hw2 / "temp1_label").write_text("edge\n", encoding="utf-8")
    (hw2 / "temp1_input").write_text("71000\n", encoding="utf-8")
    (hw2 / "temp2_label").write_text("junction\n", encoding="utf-8")
    (hw2 / "temp2_input").write_text("93000\n", encoding="utf-8")
    (hw2 / "temp3_label").write_text("mem\n", encoding="utf-8")
    (hw2 / "temp3_input").write_text("74000\n", encoding="utf-8")

    # Connector symlink directory like card1-DP-1 must be ignored
    (drm / "card1-DP-1").mkdir()

    gpus = read_amd_sysfs_gpus(drm_root=drm)
    assert len(gpus) == 2
    g = gpus[0]
    assert g["id"] == "amd:1"
    assert g["source"] == "sysfs"
    assert g["name"] == "AMD Radeon RX 7800 XT"
    assert g["utilization_percent"] == 45.0
    assert g["vram_percent"] == 50.0
    assert g["temperature_c"] == 58.0
    assert g["temperature_sensor"] == "gpu"
    assert g["power_draw_w"] == 142.0
    assert g["power_limit_w"] == 263.0
    assert g["fan_speed_percent"] == 50.2
    assert g["clock_mhz"] == 2124.0

    g2 = gpus[1]
    assert g2["id"] == "amd:2"
    assert g2["temperature_c"] == 93.0
    assert g2["temperature_sensor"] == "junction"
    assert g2["temperature_edge_c"] == 71.0
    assert g2["temperature_memory_c"] == 74.0


def test_collector_real_host_and_demo_history() -> None:
    # Real host collector should succeed on Linux without optional deps
    real = SystemStatsCollector(demo_mode=False)
    snap1 = real.collect(force=True)
    snap2 = real.collect(force=True)
    assert snap1["simulated"] is False
    assert snap1["cpu"]["logical_cores"] >= 1
    assert snap1["memory"]["total_bytes"] is not None
    assert snap1["disk"]["total_bytes"] is not None
    assert len(snap2["cpu"]["history"]) >= 2

    # Demo collector reacts to busy state and tracks GPU sparkline history
    busy = False
    demo = SystemStatsCollector(demo_mode=True, is_busy_fn=lambda: busy)
    idle_snap = demo.collect(force=True)
    busy = True
    busy_snap = demo.collect(force=True)
    assert idle_snap["simulated"] is True
    assert len(busy_snap["gpus"]) == 1
    assert len(busy_snap["gpus"][0]["history"]) == 2
    assert busy_snap["gpus"][0]["utilization_percent"] > idle_snap["gpus"][0]["utilization_percent"]


def test_system_stats_api_endpoint_and_sse_streaming() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    runtime._stats_interval_seconds = 0.05
    try:
        client = TestClient(create_app(runtime))
        resp = client.get("/api/system/stats")
        assert resp.status_code == 200
        data = resp.json()
        assert data["simulated"] is True
        assert data["hostname"] == "vibefab-demo-node"
        assert data["cpu"]["usage_percent"] is not None
        assert data["cpu"]["temperature_c"] is not None
        assert data["memory"]["usage_percent"] is not None
        assert len(data["gpus"]) == 1
        assert data["gpus"][0]["vendor"] == "nvidia"

        # Refresh param forces a new sample and grows rolling history
        resp2 = client.get("/api/system/stats?refresh=true")
        assert resp2.status_code == 200
        assert len(resp2.json()["cpu"]["history"]) >= 2

        # Verify demand-driven SSE publisher pushes live system_stats events
        async def _check_sub() -> dict[str, object]:
            sub = runtime.subscribe()
            _, queue = sub
            try:
                event = await asyncio.wait_for(queue.get(), timeout=1.0)
                return event
            finally:
                runtime.unsubscribe(sub)

        ev = asyncio.run(_check_sub())
        assert ev["type"] == "system_stats"
        assert isinstance(ev["stats"], dict)
    finally:
        runtime.close()


def test_windows_host_skips_amd_probes_and_keeps_nvidia_monitoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stats_mod.platform, "system", lambda: "Windows")
    monkeypatch.setattr(stats_mod.platform, "release", lambda: "11")
    monkeypatch.setattr(stats_mod.platform, "machine", lambda: "AMD64")

    which_calls: list[str] = []

    def fake_which(name: str) -> str | None:
        which_calls.append(name)
        mapping = {
            "nvidia-smi": r"C:\Windows\System32\nvidia-smi.exe",
            "amd-smi": r"C:\Program Files\AMD\amd-smi.exe",
            "rocm-smi": r"C:\Program Files\AMD\rocm-smi.exe",
        }
        return mapping.get(name)

    monkeypatch.setattr(stats_mod.shutil, "which", fake_which)
    monkeypatch.setattr(stats_mod.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    sysfs_called = False

    def fail_sysfs(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal sysfs_called
        sysfs_called = True
        return []

    monkeypatch.setattr(stats_mod, "read_amd_sysfs_gpus", fail_sysfs)

    run_calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        run_calls.append((list(args), dict(kwargs)))
        assert args[0] == r"C:\Windows\System32\nvidia-smi.exe"
        return subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stdout="0, NVIDIA GeForce RTX 4090, 42, 30, 10240, 24576, 58, 190.5, 450.0, 40, 2400\n",
            stderr="",
        )

    monkeypatch.setattr(stats_mod.subprocess, "run", fake_run)

    collector = SystemStatsCollector(demo_mode=False)
    assert which_calls == ["nvidia-smi"]
    assert collector._amd_smi_bin is None
    assert collector._rocm_smi_bin is None

    gpus, probes = collector._read_gpus()
    assert not sysfs_called
    assert len(run_calls) == 1
    assert run_calls[0][1]["stdin"] is subprocess.DEVNULL
    assert run_calls[0][1]["creationflags"] == 0x08000000
    assert probes == {
        "nvidia_smi": True,
        "amd_smi": False,
        "rocm_smi": False,
        "amd_sysfs": False,
    }
    assert len(gpus) == 1
    assert gpus[0]["vendor"] == "nvidia"
    assert gpus[0]["name"] == "NVIDIA GeForce RTX 4090"


def test_wsl_rejects_windows_interop_amd_binaries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stats_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(stats_mod.platform, "release", lambda: "5.15.153.1-microsoft-standard-WSL2")
    monkeypatch.setattr(
        stats_mod.shutil,
        "which",
        lambda name: {
            "nvidia-smi": "/usr/lib/wsl/lib/nvidia-smi",
            "amd-smi": "/mnt/c/Program Files/AMD/amd-smi",
            "rocm-smi": "/mnt/c/Windows/System32/rocm-smi.exe",
        }.get(name),
    )

    collector = SystemStatsCollector(demo_mode=False)
    assert collector._is_wsl is True
    assert collector._nvidia_smi_bin == "/usr/lib/wsl/lib/nvidia-smi"
    assert collector._amd_smi_bin is None
    assert collector._rocm_smi_bin is None


def test_unproductive_gpu_probes_auto_disable_while_active_probes_recover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stats_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(stats_mod.platform, "release", lambda: "6.8.0-generic")
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    monkeypatch.setattr(
        stats_mod.shutil,
        "which",
        lambda name: {
            "nvidia-smi": "/usr/bin/nvidia-smi",
            "amd-smi": "/opt/rocm/bin/amd-smi",
            "rocm-smi": "/opt/rocm/bin/rocm-smi",
        }.get(name),
    )

    sysfs_calls = 0

    def fake_sysfs(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal sysfs_calls
        sysfs_calls += 1
        return []

    monkeypatch.setattr(stats_mod, "read_amd_sysfs_gpus", fake_sysfs)

    commands: list[list[str]] = []
    nvidia_fail_next = False

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(list(args))
        if args[0] == "/usr/bin/nvidia-smi":
            if nvidia_fail_next:
                return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="busy")
            return subprocess.CompletedProcess(
                args=args,
                returncode=0,
                stdout="0, NVIDIA RTX 5090, 55, 40, 12000, 32768, 61, 280.0, 575.0, 45, 2600\n",
                stderr="",
            )
        return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="no amd gpu")

    monkeypatch.setattr(stats_mod.subprocess, "run", fake_run)

    collector = SystemStatsCollector(demo_mode=False)

    # Poll 1: nvidia-smi succeeds; amd-smi metric fails (static never called);
    # rocm-smi fails; amd_sysfs returns empty -> all AMD probes auto-disabled.
    gpus1, probes1 = collector._read_gpus()
    assert len(gpus1) == 1
    assert probes1["nvidia_smi"] is True
    assert probes1["amd_smi"] is False
    assert probes1["rocm_smi"] is False
    assert probes1["amd_sysfs"] is False
    assert sysfs_calls == 1
    assert [c[0] for c in commands] == [
        "/usr/bin/nvidia-smi",
        "/opt/rocm/bin/amd-smi",
        "/opt/rocm/bin/rocm-smi",
    ]
    assert commands[1] == ["/opt/rocm/bin/amd-smi", "metric", "--json"]

    # Poll 2: transient nvidia-smi failure must NOT disable nvidia-smi, and AMD probes stay disabled.
    commands.clear()
    nvidia_fail_next = True
    gpus2, probes2 = collector._read_gpus()
    assert gpus2 == []
    assert probes2["nvidia_smi"] is False
    assert [c[0] for c in commands] == ["/usr/bin/nvidia-smi"]
    assert sysfs_calls == 1

    # Poll 3: nvidia-smi recovers cleanly.
    commands.clear()
    nvidia_fail_next = False
    gpus3, probes3 = collector._read_gpus()
    assert len(gpus3) == 1
    assert probes3["nvidia_smi"] is True
    assert [c[0] for c in commands] == ["/usr/bin/nvidia-smi"]


def test_amd_smi_loads_static_metadata_lazily_only_after_metric_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stats_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(stats_mod.platform, "release", lambda: "6.8.0-generic")
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    monkeypatch.setattr(
        stats_mod.shutil,
        "which",
        lambda name: "/opt/rocm/bin/amd-smi" if name == "amd-smi" else None,
    )

    metric_json = json.dumps(
        {
            "gpu_data": [
                {
                    "gpu": 0,
                    "usage": {"gfx_activity": {"value": 64, "unit": "%"}},
                    "temperature": {"hotspot": {"value": 78, "unit": "C"}},
                }
            ]
        }
    )
    static_json = json.dumps(
        [
            {
                "gpu": 0,
                "asic": {"market_name": "AMD Radeon AI PRO R9700"},
                "limit": {"max_power": {"value": 300, "unit": "W"}},
            }
        ]
    )

    commands: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(list(args))
        if args[1] == "metric":
            return subprocess.CompletedProcess(args=args, returncode=0, stdout=metric_json, stderr="")
        if args[1] == "static":
            return subprocess.CompletedProcess(args=args, returncode=0, stdout=static_json, stderr="")
        raise AssertionError(f"Unexpected command: {args}")

    monkeypatch.setattr(stats_mod.subprocess, "run", fake_run)

    collector = SystemStatsCollector(demo_mode=False)

    gpus1, probes1 = collector._read_gpus()
    assert probes1["amd_smi"] is True
    assert len(gpus1) == 1
    assert gpus1[0]["name"] == "AMD Radeon AI PRO R9700"
    assert gpus1[0]["power_limit_w"] == 300.0
    assert commands == [
        ["/opt/rocm/bin/amd-smi", "metric", "--json"],
        ["/opt/rocm/bin/amd-smi", "static", "--json"],
    ]

    # Second poll uses cached static metadata without re-running `amd-smi static`
    commands.clear()
    gpus2, probes2 = collector._read_gpus()
    assert probes2["amd_smi"] is True
    assert gpus2[0]["name"] == "AMD Radeon AI PRO R9700"
    assert commands == [["/opt/rocm/bin/amd-smi", "metric", "--json"]]

