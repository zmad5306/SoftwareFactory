"""Live host CPU, memory, thermal, disk, and NVIDIA/AMD GPU telemetry collector."""

from __future__ import annotations

import csv
import io
import json
import math
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_PROC_STAT = Path("/proc/stat")
_PROC_MEMINFO = Path("/proc/meminfo")
_PROC_CPUINFO = Path("/proc/cpuinfo")
_PROC_UPTIME = Path("/proc/uptime")
_SYS_HWMON = Path("/sys/class/hwmon")
_SYS_THERMAL = Path("/sys/class/thermal")
_SYS_CPUFREQ = Path("/sys/devices/system/cpu")
_SYS_DRM = Path("/sys/class/drm")

_SMI_TIMEOUT_SECONDS = 2.5
_HISTORY_MAXLEN = 45

_NVIDIA_QUERY_FIELDS = (
    "index,name,utilization.gpu,utilization.memory,"
    "memory.used,memory.total,temperature.gpu,"
    "power.draw,power.limit,fan.speed,clocks.current.graphics"
)

_CARD_NAME_RE = re.compile(r"^card(\d+)$")
_MHZ_RE = re.compile(r"(\d+(?:\.\d+)?)\s*mhz", re.IGNORECASE)
_WSL_WINDOWS_MOUNT_RE = re.compile(r"^/mnt/[a-zA-Z]/")
_WINDOWS_EXEC_SUFFIXES: tuple[str, ...] = (
    ".exe",
    ".bat",
    ".cmd",
    ".com",
    ".ps1",
    ".vbs",
    ".msi",
)


def _is_wsl_environment(system_name: str | None = None, release: str | None = None) -> bool:
    """Return True when running Linux inside Windows Subsystem for Linux (WSL)."""
    sys_name = platform.system() if system_name is None else system_name
    if sys_name != "Linux":
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    rel = (platform.release() if release is None else release).lower()
    return "microsoft" in rel or "wsl" in rel


def _is_windows_interop_binary(path: str) -> bool:
    """Return True if a resolved binary path points to a Windows mount or executable."""
    lower = path.lower()
    if lower.endswith(_WINDOWS_EXEC_SUFFIXES):
        return True
    return bool(_WSL_WINDOWS_MOUNT_RE.match(path))


def _discover_nvidia_smi(*, is_windows: bool) -> str | None:
    """Locate `nvidia-smi` on PATH (with standard Windows NVSMI fallback)."""
    resolved = shutil.which("nvidia-smi")
    if resolved:
        return resolved
    if is_windows:
        program_files = os.environ.get("PROGRAMFILES") or r"C:\Program Files"
        candidate = Path(program_files) / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _discover_linux_amd_cli(name: str, *, is_linux: bool, is_wsl: bool) -> str | None:
    """Locate Linux-only AMD ROCm CLIs (`amd-smi`/`rocm-smi`), skipping non-Linux hosts and WSL Windows mounts."""
    if not is_linux:
        return None
    resolved = shutil.which(name)
    if not resolved:
        return None
    if is_wsl and _is_windows_interop_binary(resolved):
        return None
    return resolved

# Lower rank = higher preference for CPU package/die temperature.
_CPU_HWMON_DRIVERS: dict[str, int] = {
    "coretemp": 0,
    "k10temp": 0,
    "zenpower": 0,
    "zenpower3": 0,
    "zenpower5": 0,
    "k8temp": 0,
    "cpu_thermal": 1,
    "soc_thermal": 1,
    "arm_thermal": 1,
    "bcm2835_thermal": 1,
    "sbtsi": 1,
    "thinkpad": 2,
    "dell_smm": 2,
    "asus-ec-sensors": 2,
    "asus_ec_sensors": 2,
    "gigabyte_waterforce": 3,
    "nct6683": 3,
    "nct6687": 3,
    "nct6775": 3,
    "nct6776": 3,
    "nct6779": 3,
    "nct6791": 3,
    "nct6792": 3,
    "nct6793": 3,
    "nct6795": 3,
    "nct6796": 3,
    "nct6797": 3,
    "nct6798": 3,
    "nct6799": 3,
    "it8688": 3,
    "it8689": 3,
    "it87": 3,
    "it8792": 3,
    "acpitz": 4,
}

_SUPERIO_CPU_DRIVERS: frozenset[str] = frozenset(
    {
        "gigabyte_waterforce",
        "nct6683",
        "nct6687",
        "nct6775",
        "nct6776",
        "nct6779",
        "nct6791",
        "nct6792",
        "nct6793",
        "nct6795",
        "nct6796",
        "nct6797",
        "nct6798",
        "nct6799",
        "it8688",
        "it8689",
        "it87",
        "it8792",
    }
)

_BOARD_EC_CPU_DRIVERS: frozenset[str] = frozenset(
    {
        "thinkpad",
        "dell_smm",
        "asus-ec-sensors",
        "asus_ec_sensors",
    }
)

_CPU_EXCLUDED_LABEL_TOKENS: tuple[str, ...] = (
    "pch",
    "chipset",
    "vrm",
    "motherboard",
    "systin",
    "auxtin",
    "water",
    "coolant",
    "ambient",
    "dimm",
    "gpu",
    "nvme",
    "ssd",
    "t_sensor",
    "cpu_opt",
    "cpu opt",
    "chassis",
    "case",
)

_CPU_INCLUDED_LABEL_TOKENS: tuple[str, ...] = (
    "tdie",
    "package",
    "pkg",
    "tctl",
    "peci",
    "tsi0",
    "tccd",
    "core",
    "cputin",
    "cpu",
)


def _safe_float(value: Any) -> float | None:
    """Convert raw numeric or string values to float, ignoring N/A placeholders."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, dict):
        if "value" in value:
            return _safe_float(value["value"])
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        lower = cleaned.lower()
        if lower in {"n/a", "[n/a]", "not supported", "[not supported]", "na", "none", "unknown", "-"}:
            return None
        # Strip trailing common units when simple strings are passed.
        cleaned = re.sub(r"\s*(%|c|°c|w|mhz|ghz|mb|mib|gb|gib|rpm)$", "", cleaned, flags=re.IGNORECASE)
        try:
            f = float(cleaned)
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def _valid_temp_c(value: Any, *, min_c: float = 0.5, max_c: float = 150.0) -> float | None:
    """Parse a Celsius reading and ignore invalid/sentinel values such as 0 or -1."""
    val = _safe_float(value)
    if val is None or not (min_c <= val <= max_c):
        return None
    return round(val, 1)


def _cpu_label_priority(label_lower: str) -> int:
    """Rank CPU thermal sensor labels (lower = closer to actual silicon die/package)."""
    if any(k in label_lower for k in ("tdie", "package", "pkg")):
        return 0
    if any(k in label_lower for k in ("tctl", "peci", "tsi0")):
        return 1
    if any(k in label_lower for k in ("tccd", "core")):
        return 2
    if any(k in label_lower for k in ("cpu", "cputin")):
        return 3
    return 4


def _is_valid_board_cpu_label(driver: str, label_lower: str) -> bool:
    """Filter out chipset/VRM/ambient sensors on multi-sensor board and EC drivers."""
    if driver in _SUPERIO_CPU_DRIVERS:
        if not label_lower:
            return False
        if any(tok in label_lower for tok in _CPU_EXCLUDED_LABEL_TOKENS):
            return False
        return any(tok in label_lower for tok in _CPU_INCLUDED_LABEL_TOKENS)
    if driver in _BOARD_EC_CPU_DRIVERS and label_lower:
        if any(tok in label_lower for tok in _CPU_EXCLUDED_LABEL_TOKENS):
            return False
        return any(tok in label_lower for tok in _CPU_INCLUDED_LABEL_TOKENS)
    return True


def _extract_mb(value: Any) -> float | None:
    """Convert a memory quantity (raw MB or `{"value": ..., "unit": ...}`) into MiB/MB."""
    if value is None:
        return None
    if isinstance(value, dict):
        num = _safe_float(value.get("value"))
        if num is None:
            return None
        unit = str(value.get("unit") or "MB").strip().lower()
        if unit in {"b", "bytes", "byte"}:
            return round(num / (1024.0 * 1024.0), 1)
        if unit in {"kb", "kib", "k"}:
            return round(num / 1024.0, 1)
        if unit in {"gb", "gib", "g"}:
            return round(num * 1024.0, 1)
        return round(num, 1)
    num = _safe_float(value)
    return round(num, 1) if num is not None else None


def _compute_vram_percent(used_mb: float | None, total_mb: float | None) -> float | None:
    if used_mb is None or total_mb is None or total_mb <= 0:
        return None
    return round(max(0.0, min(100.0, (used_mb / total_mb) * 100.0)), 1)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Pure parsers (unit-testable without hardware dependencies)
# ---------------------------------------------------------------------------


def parse_proc_stat_cpu(text: str) -> tuple[int, int] | None:
    """Parse aggregate `(idle_ticks, total_ticks)` from Linux `/proc/stat`."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            parts = line.split()[1:]
            if len(parts) < 4:
                return None
            try:
                nums = [int(p) for p in parts[:10]]
            except ValueError:
                return None
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            return idle, total
    return None


def parse_proc_meminfo(text: str) -> dict[str, Any] | None:
    """Parse memory and swap usage bytes from Linux `/proc/meminfo`."""
    values_kb: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        tokens = rest.strip().split()
        if not tokens:
            continue
        try:
            values_kb[key.strip()] = int(tokens[0])
        except ValueError:
            continue

    mem_total_kb = values_kb.get("MemTotal")
    if mem_total_kb is None or mem_total_kb <= 0:
        return None

    mem_avail_kb = values_kb.get("MemAvailable")
    if mem_avail_kb is None:
        mem_avail_kb = (
            values_kb.get("MemFree", 0)
            + values_kb.get("Buffers", 0)
            + values_kb.get("Cached", 0)
        )
    mem_avail_kb = max(0, min(mem_total_kb, mem_avail_kb))
    mem_used_kb = max(0, mem_total_kb - mem_avail_kb)

    swap_total_kb = max(0, values_kb.get("SwapTotal", 0))
    swap_free_kb = max(0, min(swap_total_kb, values_kb.get("SwapFree", 0)))
    swap_used_kb = max(0, swap_total_kb - swap_free_kb)

    total_bytes = mem_total_kb * 1024
    used_bytes = mem_used_kb * 1024
    available_bytes = mem_avail_kb * 1024
    swap_total_bytes = swap_total_kb * 1024
    swap_used_bytes = swap_used_kb * 1024

    return {
        "total_bytes": total_bytes,
        "used_bytes": used_bytes,
        "available_bytes": available_bytes,
        "usage_percent": round((used_bytes / total_bytes) * 100.0, 1),
        "swap_total_bytes": swap_total_bytes,
        "swap_used_bytes": swap_used_bytes,
        "swap_percent": round((swap_used_bytes / swap_total_bytes) * 100.0, 1)
        if swap_total_bytes > 0
        else 0.0,
    }


def read_linux_cpu_temperature(
    hwmon_root: Path = _SYS_HWMON,
    thermal_root: Path = _SYS_THERMAL,
) -> tuple[float | None, str | None]:
    """Read CPU package/die temperature in Celsius from Linux hwmon/thermal sysfs."""
    # Unified candidates across hwmon and thermal_zone:
    # (driver_rank, label_priority, temp_c, sensor_label)
    candidates: list[tuple[int, int, float, str]] = []

    if hwmon_root.is_dir():
        try:
            hwmon_dirs = sorted(hwmon_root.iterdir())
        except OSError:
            hwmon_dirs = []
        for hwmon_dir in hwmon_dirs:
            driver = (_read_text(hwmon_dir / "name") or "").lower()
            if not driver:
                continue
            rank = _CPU_HWMON_DRIVERS.get(driver)
            if rank is None:
                continue
            try:
                temp_inputs = sorted(hwmon_dir.glob("temp*_input"))
            except OSError:
                continue
            for temp_file in temp_inputs:
                raw = _read_text(temp_file)
                if raw is None:
                    continue
                try:
                    temp_c = int(raw) / 1000.0
                except ValueError:
                    continue
                if not (0.5 <= temp_c <= 135.0):
                    continue
                prefix = temp_file.name.replace("_input", "")
                label = _read_text(hwmon_dir / f"{prefix}_label") or ""
                label_lower = label.lower()

                if not _is_valid_board_cpu_label(driver, label_lower):
                    continue

                label_prio = _cpu_label_priority(label_lower)
                sensor_desc = f"{driver} · {label}" if label else driver
                candidates.append((rank, label_prio, round(temp_c, 1), sensor_desc))

    # Also evaluate /sys/class/thermal/thermal_zone* in the same ranking so
    # accurate zones (e.g. x86_pkg_temp) outrank low-priority hwmon acpitz.
    if thermal_root.is_dir():
        try:
            zones = sorted(thermal_root.glob("thermal_zone*"))
        except OSError:
            zones = []
        for zone in zones:
            ztype = (_read_text(zone / "type") or "").strip()
            ztype_lower = ztype.lower()
            raw = _read_text(zone / "temp")
            if raw is None:
                continue
            try:
                temp_c = int(raw) / 1000.0
            except ValueError:
                continue
            if not (0.5 <= temp_c <= 135.0):
                continue
            if "x86_pkg_temp" in ztype_lower:
                zrank, zlabel_prio = 1, 0
            elif any(k in ztype_lower for k in ("cpu", "tcpu", "soc", "core")) and not any(
                tok in ztype_lower for tok in _CPU_EXCLUDED_LABEL_TOKENS
            ):
                zrank, zlabel_prio = 1, 2
            elif "acpitz" in ztype_lower:
                zrank, zlabel_prio = 4, 4
            else:
                continue
            candidates.append((zrank, zlabel_prio, round(temp_c, 1), ztype or zone.name))

    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1], -item[2]))
        _, _, best_temp, best_sensor = candidates[0]
        return best_temp, best_sensor

    # Optional psutil fallback (macOS / other Linux distributions) when querying host sysfs
    if hwmon_root == _SYS_HWMON and thermal_root == _SYS_THERMAL:
        try:
            import psutil  # type: ignore[import-untyped]

            sensors_fn = getattr(psutil, "sensors_temperatures", None)
            if callable(sensors_fn):
                temps = sensors_fn() or {}
                psutil_candidates: list[tuple[int, int, float, str]] = []
                for key, entries in temps.items():
                    driver = str(key).lower()
                    rank = _CPU_HWMON_DRIVERS.get(driver)
                    if rank is None or not entries:
                        continue
                    for entry in entries:
                        cur = _valid_temp_c(getattr(entry, "current", None), max_c=135.0)
                        if cur is None:
                            continue
                        lbl = str(getattr(entry, "label", "") or "").strip()
                        lbl_lower = lbl.lower()
                        if not _is_valid_board_cpu_label(driver, lbl_lower):
                            continue
                        label_prio = _cpu_label_priority(lbl_lower)
                        desc = f"{key} · {lbl}" if lbl else str(key)
                        psutil_candidates.append((rank, label_prio, cur, desc))
                if psutil_candidates:
                    psutil_candidates.sort(key=lambda item: (item[0], item[1], -item[2]))
                    _, _, best_temp, best_sensor = psutil_candidates[0]
                    return best_temp, best_sensor
        except Exception:  # noqa: BLE001
            pass

    return None, None


def parse_nvidia_smi_csv(stdout: str) -> list[dict[str, Any]]:
    """Parse CSV output from `nvidia-smi --query-gpu=... --format=csv,noheader,nounits`."""
    gpus: list[dict[str, Any]] = []
    reader = csv.reader(io.StringIO(stdout.strip()))
    for row_idx, row in enumerate(reader):
        if len(row) < 7:
            continue
        cells = [cell.strip() for cell in row]
        idx_val = _safe_float(cells[0])
        gpu_index = int(idx_val) if idx_val is not None else row_idx
        name = cells[1] or f"NVIDIA GPU {gpu_index}"
        util_gpu = _safe_float(cells[2])
        util_mem = _safe_float(cells[3])
        mem_used = _safe_float(cells[4])
        mem_total = _safe_float(cells[5])
        temp_c = _valid_temp_c(cells[6])
        power_draw = _safe_float(cells[7]) if len(cells) > 7 else None
        power_limit = _safe_float(cells[8]) if len(cells) > 8 else None
        fan_speed = _safe_float(cells[9]) if len(cells) > 9 else None
        clock_mhz = _safe_float(cells[10]) if len(cells) > 10 else None

        gpus.append(
            {
                "id": f"nvidia:{gpu_index}",
                "index": gpu_index,
                "vendor": "nvidia",
                "source": "nvidia-smi",
                "name": name,
                "utilization_percent": round(util_gpu, 1) if util_gpu is not None else None,
                "memory_utilization_percent": round(util_mem, 1) if util_mem is not None else None,
                "memory_used_mb": round(mem_used, 1) if mem_used is not None else None,
                "memory_total_mb": round(mem_total, 1) if mem_total is not None else None,
                "vram_percent": _compute_vram_percent(mem_used, mem_total),
                "temperature_c": temp_c,
                "temperature_sensor": "gpu" if temp_c is not None else None,
                "temperature_edge_c": None,
                "temperature_memory_c": None,
                "power_draw_w": round(power_draw, 1) if power_draw is not None else None,
                "power_limit_w": round(power_limit, 1) if power_limit is not None else None,
                "fan_speed_percent": round(fan_speed, 1) if fan_speed is not None else None,
                "clock_mhz": round(clock_mhz, 0) if clock_mhz is not None else None,
            }
        )
    return gpus


def _unwrap_amd_smi_list(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        for key in ("gpu_data", "gpus", "data"):
            nested = raw.get(key)
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
    return []


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def parse_amd_smi_json(
    metric_stdout: str,
    static_stdout: str | None = None,
) -> list[dict[str, Any]]:
    """Parse JSON output from `amd-smi metric --json` (and optional `amd-smi static --json`)."""
    try:
        metric_parsed = json.loads(metric_stdout)
    except json.JSONDecodeError:
        return []

    metric_entries = _unwrap_amd_smi_list(metric_parsed)
    if not metric_entries:
        return []

    static_by_idx: dict[int, dict[str, Any]] = {}
    if static_stdout:
        try:
            static_parsed = json.loads(static_stdout)
            for idx, entry in enumerate(_unwrap_amd_smi_list(static_parsed)):
                gpu_idx_val = _safe_float(entry.get("gpu"))
                gpu_idx = int(gpu_idx_val) if gpu_idx_val is not None else idx
                static_by_idx[gpu_idx] = entry
        except json.JSONDecodeError:
            pass

    gpus: list[dict[str, Any]] = []
    for row_idx, entry in enumerate(metric_entries):
        gpu_idx_val = _safe_float(entry.get("gpu"))
        gpu_index = int(gpu_idx_val) if gpu_idx_val is not None else row_idx
        static_info = static_by_idx.get(gpu_index, {})
        asic = _as_dict(static_info.get("asic"))
        limit_info = _as_dict(static_info.get("limit"))

        name = (
            str(asic.get("market_name") or "").strip()
            or str(static_info.get("market_name") or "").strip()
            or str(entry.get("market_name") or "").strip()
            or f"AMD GPU {gpu_index}"
        )

        usage = _as_dict(entry.get("usage"))
        util_gpu = _safe_float(
            usage.get("gfx_activity")
            if "gfx_activity" in usage
            else usage.get("gpu_activity")
        )
        util_mem = _safe_float(
            usage.get("umc_activity")
            if "umc_activity" in usage
            else usage.get("mm_activity")
        )

        temp_block = {str(k).lower(): v for k, v in _as_dict(entry.get("temperature")).items()}
        hotspot_c: float | None = None
        for tkey in ("hotspot", "junction", "hotspot_temp", "junction_temp"):
            hotspot_c = _valid_temp_c(temp_block.get(tkey))
            if hotspot_c is not None:
                break
        edge_c: float | None = None
        for tkey in ("edge", "edge_temp"):
            edge_c = _valid_temp_c(temp_block.get(tkey))
            if edge_c is not None:
                break
        mem_temp_c: float | None = None
        for tkey in ("mem", "memory", "vram", "mem_temp", "hbm_0", "hbm"):
            mem_temp_c = _valid_temp_c(temp_block.get(tkey))
            if mem_temp_c is not None:
                break

        # Match `amd-smi monitor` GPU_T and AMD thermal throttling limits by
        # preferring hotspot/junction temperature, falling back to edge.
        temp_c: float | None = None
        temp_sensor: str | None = None
        if hotspot_c is not None:
            temp_c = hotspot_c
            temp_sensor = "hotspot"
        elif edge_c is not None:
            temp_c = edge_c
            temp_sensor = "edge"
        else:
            for tkey in ("current", "soc", "gpu"):
                val = _valid_temp_c(temp_block.get(tkey))
                if val is not None:
                    temp_c = val
                    temp_sensor = tkey
                    break

        power_block = _as_dict(entry.get("power"))
        power_draw = None
        for pkey in ("socket_power", "average_socket_power", "current_socket_power"):
            val = _safe_float(power_block.get(pkey))
            if val is not None:
                power_draw = val
                break
        power_limit = _safe_float(power_block.get("power_limit"))
        if power_limit is None:
            power_limit = _safe_float(limit_info.get("max_power"))

        mem_block = _as_dict(entry.get("mem_usage"))
        if not mem_block:
            mem_block = _as_dict(entry.get("vram"))
        mem_used = _extract_mb(
            mem_block.get("used_vram")
            if mem_block.get("used_vram") is not None
            else mem_block.get("used_visible_vram", mem_block.get("used"))
        )
        mem_total = _extract_mb(
            mem_block.get("total_vram")
            if mem_block.get("total_vram") is not None
            else mem_block.get("total_visible_vram", mem_block.get("total"))
        )
        if mem_total is None:
            static_vram = _as_dict(static_info.get("vram"))
            mem_total = _extract_mb(static_vram.get("size"))

        fan_block = _as_dict(entry.get("fan"))
        fan_speed = _safe_float(fan_block.get("usage"))

        clock_block = _as_dict(entry.get("clock"))
        clock_mhz = None
        for ckey in ("gfx_0", "gfx", "sclk"):
            cval = clock_block.get(ckey)
            if isinstance(cval, dict):
                clock_mhz = _safe_float(cval.get("clk"))
            else:
                clock_mhz = _safe_float(cval)
            if clock_mhz is not None:
                break

        gpus.append(
            {
                "id": f"amd:{gpu_index}",
                "index": gpu_index,
                "vendor": "amd",
                "source": "amd-smi",
                "name": name,
                "utilization_percent": round(util_gpu, 1) if util_gpu is not None else None,
                "memory_utilization_percent": round(util_mem, 1) if util_mem is not None else None,
                "memory_used_mb": mem_used,
                "memory_total_mb": mem_total,
                "vram_percent": _compute_vram_percent(mem_used, mem_total),
                "temperature_c": temp_c,
                "temperature_sensor": temp_sensor,
                "temperature_edge_c": edge_c,
                "temperature_memory_c": mem_temp_c,
                "power_draw_w": round(power_draw, 1) if power_draw is not None else None,
                "power_limit_w": round(power_limit, 1) if power_limit is not None else None,
                "fan_speed_percent": round(fan_speed, 1) if fan_speed is not None else None,
                "clock_mhz": round(clock_mhz, 0) if clock_mhz is not None else None,
            }
        )
    return gpus


def parse_rocm_smi_json(stdout: str) -> list[dict[str, Any]]:
    """Parse JSON output from legacy `rocm-smi ... --json`."""
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, dict):
        return []

    gpus: list[dict[str, Any]] = []
    for card_key, data in sorted(parsed.items()):
        if not isinstance(data, dict):
            continue
        match = _CARD_NAME_RE.match(card_key)
        if not match:
            continue
        gpu_index = int(match.group(1))

        lower_map = {str(k).lower(): v for k, v in data.items()}

        def _find_by_substrings(
            needles: tuple[str, ...],
            mapping: dict[str, Any] = lower_map,
        ) -> Any:
            for needle in needles:
                for k, v in mapping.items():
                    if needle in k:
                        return v
            return None

        name = (
            str(lower_map.get("card series") or "").strip()
            or str(lower_map.get("card model") or "").strip()
            or f"AMD GPU {gpu_index}"
        )
        util_gpu = _safe_float(_find_by_substrings(("gpu use (%)", "gpu use")))
        util_mem = _safe_float(_find_by_substrings(("gpu memory allocated", "memory use")))

        junction_c = _valid_temp_c(
            _find_by_substrings(
                (
                    "temperature (sensor junction)",
                    "temperature (sensor hotspot)",
                    "sensor junction",
                    "sensor hotspot",
                )
            )
        )
        edge_c = _valid_temp_c(
            _find_by_substrings(
                (
                    "temperature (sensor edge)",
                    "sensor edge",
                )
            )
        )
        mem_temp_c = _valid_temp_c(
            _find_by_substrings(
                (
                    "temperature (sensor memory)",
                    "temperature (sensor hbm",
                    "sensor memory",
                )
            )
        )
        temp_c: float | None = None
        temp_sensor: str | None = None
        if junction_c is not None:
            temp_c = junction_c
            temp_sensor = "junction"
        elif edge_c is not None:
            temp_c = edge_c
            temp_sensor = "edge"
        else:
            fallback_temp = _valid_temp_c(_find_by_substrings(("temperature",)))
            if fallback_temp is not None:
                temp_c = fallback_temp
                temp_sensor = "gpu"

        vram_used_b = _safe_float(_find_by_substrings(("vram total used memory (b)",)))
        vram_total_b = _safe_float(_find_by_substrings(("vram total memory (b)",)))
        mem_used = round(vram_used_b / (1024.0 * 1024.0), 1) if vram_used_b is not None else None
        mem_total = round(vram_total_b / (1024.0 * 1024.0), 1) if vram_total_b is not None else None

        power_draw = _safe_float(
            _find_by_substrings(
                (
                    "average graphics package power (w)",
                    "current socket graphics package power (w)",
                    "power (w)",
                )
            )
        )
        power_limit = _safe_float(_find_by_substrings(("max graphics package power (w)", "power cap (w)")))
        fan_speed = _safe_float(_find_by_substrings(("fan speed (%)",)))

        clock_raw = str(_find_by_substrings(("sclk clock speed", "sclk")) or "")
        clock_match = _MHZ_RE.search(clock_raw)
        clock_mhz = float(clock_match.group(1)) if clock_match else _safe_float(clock_raw)

        gpus.append(
            {
                "id": f"amd:{gpu_index}",
                "index": gpu_index,
                "vendor": "amd",
                "source": "rocm-smi",
                "name": name,
                "utilization_percent": round(util_gpu, 1) if util_gpu is not None else None,
                "memory_utilization_percent": round(util_mem, 1) if util_mem is not None else None,
                "memory_used_mb": mem_used,
                "memory_total_mb": mem_total,
                "vram_percent": _compute_vram_percent(mem_used, mem_total),
                "temperature_c": temp_c,
                "temperature_sensor": temp_sensor,
                "temperature_edge_c": edge_c,
                "temperature_memory_c": mem_temp_c,
                "power_draw_w": round(power_draw, 1) if power_draw is not None else None,
                "power_limit_w": round(power_limit, 1) if power_limit is not None else None,
                "fan_speed_percent": round(fan_speed, 1) if fan_speed is not None else None,
                "clock_mhz": round(clock_mhz, 0) if clock_mhz is not None else None,
            }
        )
    return gpus


def _hwmon_temp_sort_key(path: Path) -> tuple[int, str]:
    match = re.search(r"(\d+)", path.name)
    return (int(match.group(1)) if match else 9999, path.name)


def read_amd_sysfs_gpus(drm_root: Path = _SYS_DRM) -> list[dict[str, Any]]:
    """Read AMD GPU telemetry directly from Linux `amdgpu` DRM sysfs when ROCm CLIs are absent."""
    if not drm_root.is_dir():
        return []
    gpus: list[dict[str, Any]] = []
    try:
        entries = sorted(drm_root.iterdir())
    except OSError:
        return []

    for card_dir in entries:
        match = _CARD_NAME_RE.match(card_dir.name)
        if not match:
            continue
        dev_dir = card_dir / "device"
        vendor = (_read_text(dev_dir / "vendor") or "").lower()
        if vendor != "0x1002":
            continue

        gpu_index = int(match.group(1))
        name = _read_text(dev_dir / "product_name") or f"AMD Radeon GPU {gpu_index}"
        util_gpu = _safe_float(_read_text(dev_dir / "gpu_busy_percent"))
        vram_used_b = _safe_float(_read_text(dev_dir / "mem_info_vram_used"))
        vram_total_b = _safe_float(_read_text(dev_dir / "mem_info_vram_total"))
        mem_used = round(vram_used_b / (1024.0 * 1024.0), 1) if vram_used_b is not None else None
        mem_total = round(vram_total_b / (1024.0 * 1024.0), 1) if vram_total_b is not None else None

        temp_c: float | None = None
        temp_sensor: str | None = None
        edge_c: float | None = None
        mem_temp_c: float | None = None
        power_draw: float | None = None
        power_limit: float | None = None
        fan_speed: float | None = None
        clock_mhz: float | None = None

        hwmon_base = dev_dir / "hwmon"
        if hwmon_base.is_dir():
            try:
                hwmons = sorted(hwmon_base.glob("hwmon*"))
            except OSError:
                hwmons = []
            if hwmons:
                hw = hwmons[0]
                labeled_temps: dict[str, float] = {}
                unlabeled_temps: list[float] = []
                try:
                    temp_files = sorted(hw.glob("temp*_input"), key=_hwmon_temp_sort_key)
                except OSError:
                    temp_files = []
                for tf in temp_files:
                    t_raw = _safe_float(_read_text(tf))
                    if t_raw is None or not (500.0 <= t_raw <= 150000.0):
                        continue
                    t_val = round(t_raw / 1000.0, 1)
                    prefix = tf.name.replace("_input", "")
                    lbl = (_read_text(hw / f"{prefix}_label") or "").strip().lower()
                    if lbl:
                        labeled_temps.setdefault(lbl, t_val)
                    else:
                        unlabeled_temps.append(t_val)

                junction_c = labeled_temps.get("junction") or labeled_temps.get("hotspot")
                edge_c = labeled_temps.get("edge")
                mem_temp_c = (
                    labeled_temps.get("mem")
                    or labeled_temps.get("memory")
                    or labeled_temps.get("vram")
                )

                if junction_c is not None:
                    temp_c = junction_c
                    temp_sensor = "junction"
                elif edge_c is not None:
                    temp_c = edge_c
                    temp_sensor = "edge"
                elif unlabeled_temps:
                    temp_c = unlabeled_temps[0]
                    temp_sensor = "gpu"

                for pf in ("power1_average", "power1_input"):
                    p_raw = _safe_float(_read_text(hw / pf))
                    if p_raw is not None and p_raw >= 0:
                        power_draw = round(p_raw / 1_000_000.0, 1)
                        break
                pcap_raw = _safe_float(_read_text(hw / "power1_cap"))
                if pcap_raw is not None and pcap_raw > 0:
                    power_limit = round(pcap_raw / 1_000_000.0, 1)
                pwm = _safe_float(_read_text(hw / "pwm1"))
                pwm_max = _safe_float(_read_text(hw / "pwm1_max")) or 255.0
                if pwm is not None and pwm_max > 0:
                    fan_speed = round(max(0.0, min(100.0, (pwm / pwm_max) * 100.0)), 1)
                freq = _safe_float(_read_text(hw / "freq1_input"))
                if freq is not None and freq > 0:
                    clock_mhz = round(freq / 1_000_000.0, 0)

        gpus.append(
            {
                "id": f"amd:{gpu_index}",
                "index": gpu_index,
                "vendor": "amd",
                "source": "sysfs",
                "name": name,
                "utilization_percent": round(util_gpu, 1) if util_gpu is not None else None,
                "memory_utilization_percent": None,
                "memory_used_mb": mem_used,
                "memory_total_mb": mem_total,
                "vram_percent": _compute_vram_percent(mem_used, mem_total),
                "temperature_c": temp_c,
                "temperature_sensor": temp_sensor,
                "temperature_edge_c": edge_c,
                "temperature_memory_c": mem_temp_c,
                "power_draw_w": power_draw,
                "power_limit_w": power_limit,
                "fan_speed_percent": fan_speed,
                "clock_mhz": clock_mhz,
            }
        )
    return gpus


# ---------------------------------------------------------------------------
# Collector service
# ---------------------------------------------------------------------------


class SystemStatsCollector:
    """Thread-safe host & GPU telemetry collector with rolling sparkline history."""

    def __init__(
        self,
        *,
        demo_mode: bool = False,
        disk_path: Path | str = "/",
        is_busy_fn: Callable[[], bool] | None = None,
        history_size: int = _HISTORY_MAXLEN,
    ) -> None:
        self.demo_mode = demo_mode
        self.disk_path = Path(disk_path)
        self._is_busy_fn = is_busy_fn
        self._history_size = max(5, history_size)

        self._lock = threading.Lock()
        self._prev_cpu_ticks: tuple[int, int] | None = None
        self._cpu_history: deque[float] = deque(maxlen=self._history_size)
        self._memory_history: deque[float] = deque(maxlen=self._history_size)
        self._gpu_histories: dict[str, deque[float]] = {}
        self._last_snapshot: dict[str, Any] | None = None
        self._last_collected_mono: float = 0.0
        self._demo_tick: int = 0
        self._started_mono: float = time.monotonic()

        # Static host metadata cached once at init
        self._hostname = "vibefab-demo-node" if demo_mode else socket.gethostname()
        self._platform = (
            "Linux 6.8.0 (x86_64)"
            if demo_mode
            else f"{platform.system()} {platform.release()} ({platform.machine()})"
        )
        self._logical_cores = 16 if demo_mode else (os.cpu_count() or 1)
        self._physical_cores = 8 if demo_mode else self._detect_physical_cores()
        self._cpu_model = (
            "AMD Ryzen 9 7950X 16-Core Processor" if demo_mode else self._detect_cpu_model()
        )

        system_name = "Linux" if demo_mode else platform.system()
        self._is_windows = not demo_mode and system_name == "Windows"
        self._is_linux = not demo_mode and system_name == "Linux"
        self._is_wsl = self._is_linux and _is_wsl_environment(system_name=system_name)

        # CLI binary discovery cached once.
        # AMD ROCm CLIs (`amd-smi`, `rocm-smi`) and `/sys/class/drm` sysfs are
        # Linux-only interfaces; never discover or execute them on Windows/macOS
        # (on Windows, PATH/PATHEXT collisions or elevated shims can trigger
        # recurring UAC prompts on every telemetry poll).
        self._nvidia_smi_bin = (
            None if demo_mode else _discover_nvidia_smi(is_windows=self._is_windows)
        )
        self._amd_smi_bin = (
            None
            if demo_mode
            else _discover_linux_amd_cli(
                "amd-smi",
                is_linux=self._is_linux,
                is_wsl=self._is_wsl,
            )
        )
        self._rocm_smi_bin = (
            None
            if demo_mode
            else _discover_linux_amd_cli(
                "rocm-smi",
                is_linux=self._is_linux,
                is_wsl=self._is_wsl,
            )
        )
        self._amd_sysfs_enabled = self._is_linux
        self._amd_static_cache: str | None = None
        self._amd_static_loaded = False
        self._nvidia_smi_seen_gpu = False
        self._amd_smi_seen_gpu = False
        self._rocm_smi_seen_gpu = False

    def _detect_cpu_model(self) -> str | None:
        text = _read_text(_PROC_CPUINFO)
        if text:
            for line in text.splitlines():
                if line.lower().startswith(("model name", "hardware", "model\t")):
                    _, _, rhs = line.partition(":")
                    cleaned = rhs.strip()
                    if cleaned:
                        return cleaned
        proc = platform.processor().strip()
        return proc or None

    def _detect_physical_cores(self) -> int | None:
        text = _read_text(_PROC_CPUINFO)
        if text:
            pairs: set[tuple[str, str]] = set()
            phys_id = "0"
            core_id: str | None = None
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped:
                    if core_id is not None:
                        pairs.add((phys_id, core_id))
                    phys_id = "0"
                    core_id = None
                    continue
                if ":" not in stripped:
                    continue
                k, v = [p.strip() for p in stripped.split(":", 1)]
                if k == "physical id":
                    phys_id = v
                elif k == "core id":
                    core_id = v
            if core_id is not None:
                pairs.add((phys_id, core_id))
            if pairs:
                return len(pairs)
        try:
            import psutil  # type: ignore[import-untyped]

            return int(psutil.cpu_count(logical=False) or 0) or None
        except Exception:  # noqa: BLE001
            return None

    def _read_cpu_usage(self) -> float | None:
        text = _read_text(_PROC_STAT)
        if text:
            cur = parse_proc_stat_cpu(text)
            if cur is not None:
                if self._prev_cpu_ticks is None:
                    self._prev_cpu_ticks = cur
                    time.sleep(0.06)
                    second_text = _read_text(_PROC_STAT)
                    if second_text:
                        second = parse_proc_stat_cpu(second_text)
                        if second is not None:
                            cur = second
                prev_idle, prev_total = self._prev_cpu_ticks
                cur_idle, cur_total = cur
                self._prev_cpu_ticks = cur
                total_delta = cur_total - prev_total
                idle_delta = cur_idle - prev_idle
                if total_delta > 0:
                    busy = max(0.0, min(100.0, ((total_delta - idle_delta) / total_delta) * 100.0))
                    return round(busy, 1)
                return 0.0

        try:
            import psutil  # type: ignore[import-untyped]

            return round(float(psutil.cpu_percent(interval=None)), 1)
        except Exception:  # noqa: BLE001
            return None

    def _read_cpu_frequency_mhz(self) -> float | None:
        if _SYS_CPUFREQ.is_dir():
            freqs_khz: list[float] = []
            try:
                for p in _SYS_CPUFREQ.glob("cpu[0-9]*/cpufreq/scaling_cur_freq"):
                    val = _safe_float(_read_text(p))
                    if val is not None and val > 0:
                        freqs_khz.append(val)
            except OSError:
                pass
            if freqs_khz:
                return round((sum(freqs_khz) / len(freqs_khz)) / 1000.0, 0)

        text = _read_text(_PROC_CPUINFO)
        if text:
            mhz_vals: list[float] = []
            for line in text.splitlines():
                if line.lower().startswith("cpu mhz"):
                    _, _, rhs = line.partition(":")
                    val = _safe_float(rhs)
                    if val is not None and val > 0:
                        mhz_vals.append(val)
            if mhz_vals:
                return round(sum(mhz_vals) / len(mhz_vals), 0)
        return None

    def _read_uptime_seconds(self) -> float | None:
        text = _read_text(_PROC_UPTIME)
        if text:
            first = text.split()[0]
            val = _safe_float(first)
            if val is not None:
                return round(val, 0)
        try:
            import psutil  # type: ignore[import-untyped]

            return round(max(0.0, time.time() - float(psutil.boot_time())), 0)
        except Exception:  # noqa: BLE001
            return None

    def _read_memory(self) -> dict[str, Any]:
        text = _read_text(_PROC_MEMINFO)
        if text:
            parsed = parse_proc_meminfo(text)
            if parsed is not None:
                return parsed
        try:
            import psutil  # type: ignore[import-untyped]

            vm = psutil.virtual_memory()
            sm = psutil.swap_memory()
            return {
                "total_bytes": int(vm.total),
                "used_bytes": int(vm.used),
                "available_bytes": int(vm.available),
                "usage_percent": round(float(vm.percent), 1),
                "swap_total_bytes": int(sm.total),
                "swap_used_bytes": int(sm.used),
                "swap_percent": round(float(sm.percent), 1) if sm.total > 0 else 0.0,
            }
        except Exception:  # noqa: BLE001
            return {
                "total_bytes": None,
                "used_bytes": None,
                "available_bytes": None,
                "usage_percent": None,
                "swap_total_bytes": None,
                "swap_used_bytes": None,
                "swap_percent": None,
            }

    def _read_disk(self) -> dict[str, Any]:
        target = self.disk_path if self.disk_path.exists() else Path("/")
        try:
            usage = shutil.disk_usage(target)
            pct = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0
            return {
                "path": str(target),
                "total_bytes": int(usage.total),
                "used_bytes": int(usage.used),
                "free_bytes": int(usage.free),
                "usage_percent": pct,
            }
        except OSError:
            return {
                "path": str(target),
                "total_bytes": None,
                "used_bytes": None,
                "free_bytes": None,
                "usage_percent": None,
            }

    def _run_smi(self, args: list[str]) -> str | None:
        creationflags = (
            int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if self._is_windows else 0
        )
        try:
            if creationflags:
                proc = subprocess.run(
                    args,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=_SMI_TIMEOUT_SECONDS,
                    check=False,
                    creationflags=creationflags,
                )
            else:
                proc = subprocess.run(
                    args,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=_SMI_TIMEOUT_SECONDS,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        return proc.stdout

    def _read_gpus(self) -> tuple[list[dict[str, Any]], dict[str, bool]]:
        gpus: list[dict[str, Any]] = []
        probes = {
            "nvidia_smi": False,
            "amd_smi": False,
            "rocm_smi": False,
            "amd_sysfs": False,
        }

        if self._nvidia_smi_bin:
            out = self._run_smi(
                [
                    self._nvidia_smi_bin,
                    f"--query-gpu={_NVIDIA_QUERY_FIELDS}",
                    "--format=csv,noheader,nounits",
                ]
            )
            nv_gpus = parse_nvidia_smi_csv(out) if out else []
            if nv_gpus:
                self._nvidia_smi_seen_gpu = True
                probes["nvidia_smi"] = True
                gpus.extend(nv_gpus)
            elif not self._nvidia_smi_seen_gpu:
                # Binary is on PATH but no NVIDIA GPU/driver responded; disable
                # so it is not respawned on every telemetry poll.
                self._nvidia_smi_bin = None

        amd_gpus: list[dict[str, Any]] = []
        if self._amd_smi_bin:
            metric_out = self._run_smi([self._amd_smi_bin, "metric", "--json"])
            if metric_out:
                amd_gpus = parse_amd_smi_json(metric_out, static_stdout=self._amd_static_cache)
                if amd_gpus and not self._amd_static_loaded:
                    self._amd_static_cache = self._run_smi([self._amd_smi_bin, "static", "--json"])
                    self._amd_static_loaded = True
                    if self._amd_static_cache:
                        amd_gpus = parse_amd_smi_json(
                            metric_out,
                            static_stdout=self._amd_static_cache,
                        )
            if amd_gpus:
                self._amd_smi_seen_gpu = True
                probes["amd_smi"] = True
            elif not self._amd_smi_seen_gpu:
                self._amd_smi_bin = None

        if not amd_gpus and self._rocm_smi_bin:
            rocm_out = self._run_smi(
                [
                    self._rocm_smi_bin,
                    "--showuse",
                    "--showmeminfo",
                    "vram",
                    "--showtemp",
                    "--showpower",
                    "--showfan",
                    "--showproductname",
                    "--showclocks",
                    "--json",
                ]
            )
            if rocm_out:
                amd_gpus = parse_rocm_smi_json(rocm_out)
            if amd_gpus:
                self._rocm_smi_seen_gpu = True
                probes["rocm_smi"] = True
            elif not self._rocm_smi_seen_gpu:
                self._rocm_smi_bin = None

        if not amd_gpus and self._amd_sysfs_enabled:
            sysfs_gpus = read_amd_sysfs_gpus()
            if sysfs_gpus:
                probes["amd_sysfs"] = True
                amd_gpus = sysfs_gpus
            else:
                self._amd_sysfs_enabled = False

        gpus.extend(amd_gpus)
        return gpus, probes

    def _collect_demo(self) -> dict[str, Any]:
        self._demo_tick += 1
        t = self._demo_tick * 0.45
        busy = bool(self._is_busy_fn()) if self._is_busy_fn else False

        base_cpu = 48.0 if busy else 19.0
        cpu_pct = round(max(4.0, min(98.0, base_cpu + 11.5 * math.sin(t) + 4.0 * math.cos(t * 2.1))), 1)
        cpu_temp = round(48.0 + (cpu_pct * 0.34) + 1.4 * math.sin(t * 0.7), 1)
        cpu_freq = round(3850.0 + (cpu_pct * 14.5), 0)
        load_1 = round(0.7 + (cpu_pct / 100.0) * 6.5, 2)
        load_5 = round(0.6 + (cpu_pct / 100.0) * 5.2, 2)
        load_15 = round(0.55 + (cpu_pct / 100.0) * 4.4, 2)

        mem_total = 64 * 1024 * 1024 * 1024
        mem_pct = round(max(24.0, min(86.0, (41.0 if busy else 34.5) + 1.8 * math.sin(t * 0.3))), 1)
        mem_used = int(mem_total * (mem_pct / 100.0))

        gpu_base = 82.0 if busy else 26.0
        gpu_util = round(max(5.0, min(99.0, gpu_base + 9.0 * math.sin(t * 1.15) + 3.5 * math.cos(t * 2.3))), 1)
        gpu_temp = round(42.0 + (gpu_util * 0.36) + 1.2 * math.sin(t * 0.6), 1)
        gpu_power = round(58.0 + (gpu_util * 3.15), 1)
        gpu_vram_used = round((18432.0 if busy else 14848.0) + 192.0 * math.sin(t * 0.25), 1)
        gpu_vram_total = 24576.0
        gpu_fan = round(max(30.0, min(88.0, 24.0 + (gpu_temp - 35.0) * 1.15)), 1)
        gpu_clock = round(1410.0 + (gpu_util * 12.6), 0)

        self._cpu_history.append(cpu_pct)
        self._memory_history.append(mem_pct)
        gpu_hist = self._gpu_histories.setdefault("nvidia:0", deque(maxlen=self._history_size))
        gpu_hist.append(gpu_util)

        return {
            "collected_at": datetime.now(UTC).isoformat(),
            "hostname": self._hostname,
            "platform": self._platform,
            "uptime_seconds": round(412_380.0 + (time.monotonic() - self._started_mono), 0),
            "simulated": True,
            "cpu": {
                "usage_percent": cpu_pct,
                "logical_cores": self._logical_cores,
                "physical_cores": self._physical_cores,
                "model_name": self._cpu_model,
                "frequency_mhz": cpu_freq,
                "load_avg": [load_1, load_5, load_15],
                "temperature_c": cpu_temp,
                "temperature_sensor": "k10temp · Tctl",
                "history": list(self._cpu_history),
            },
            "memory": {
                "total_bytes": mem_total,
                "used_bytes": mem_used,
                "available_bytes": mem_total - mem_used,
                "usage_percent": mem_pct,
                "swap_total_bytes": 16 * 1024 * 1024 * 1024,
                "swap_used_bytes": 512 * 1024 * 1024,
                "swap_percent": 3.1,
                "history": list(self._memory_history),
            },
            "disk": {
                "path": "/workspace",
                "total_bytes": 1_000_000_000_000,
                "used_bytes": 384_000_000_000,
                "free_bytes": 616_000_000_000,
                "usage_percent": 38.4,
            },
            "gpus": [
                {
                    "id": "nvidia:0",
                    "index": 0,
                    "vendor": "nvidia",
                    "source": "nvidia-smi",
                    "name": "NVIDIA GeForce RTX 4090",
                    "utilization_percent": gpu_util,
                    "memory_utilization_percent": round(min(96.0, gpu_util * 0.72), 1),
                    "memory_used_mb": gpu_vram_used,
                    "memory_total_mb": gpu_vram_total,
                    "vram_percent": _compute_vram_percent(gpu_vram_used, gpu_vram_total),
                    "temperature_c": gpu_temp,
                    "temperature_sensor": "gpu",
                    "temperature_edge_c": None,
                    "temperature_memory_c": None,
                    "power_draw_w": gpu_power,
                    "power_limit_w": 450.0,
                    "fan_speed_percent": gpu_fan,
                    "clock_mhz": gpu_clock,
                    "history": list(gpu_hist),
                }
            ],
            "gpu_probes": {
                "nvidia_smi": True,
                "amd_smi": False,
                "rocm_smi": False,
                "amd_sysfs": False,
            },
        }

    def collect(self, *, force: bool = False, min_interval_seconds: float = 0.0) -> dict[str, Any]:
        """Collect a fresh host & GPU snapshot (or return cached if within `min_interval_seconds`)."""
        with self._lock:
            now_mono = time.monotonic()
            if (
                not force
                and self._last_snapshot is not None
                and min_interval_seconds > 0.0
                and (now_mono - self._last_collected_mono) < min_interval_seconds
            ):
                return self._last_snapshot

            if self.demo_mode:
                snapshot = self._collect_demo()
                self._last_snapshot = snapshot
                self._last_collected_mono = now_mono
                return snapshot

            cpu_usage = self._read_cpu_usage()
            cpu_freq = self._read_cpu_frequency_mhz()
            cpu_temp, cpu_sensor = read_linux_cpu_temperature()
            try:
                load_raw = os.getloadavg()
                load_avg: list[float] | None = [round(v, 2) for v in load_raw]
            except (AttributeError, OSError):
                load_avg = None

            memory = self._read_memory()
            disk = self._read_disk()
            gpus, probes = self._read_gpus()

            if cpu_usage is not None:
                self._cpu_history.append(cpu_usage)
            mem_pct = memory.get("usage_percent")
            if isinstance(mem_pct, (int, float)):
                self._memory_history.append(float(mem_pct))

            for gpu in gpus:
                gid = str(gpu["id"])
                hist = self._gpu_histories.setdefault(gid, deque(maxlen=self._history_size))
                g_util = gpu.get("utilization_percent")
                if isinstance(g_util, (int, float)):
                    hist.append(float(g_util))
                gpu["history"] = list(hist)

            snapshot = {
                "collected_at": datetime.now(UTC).isoformat(),
                "hostname": self._hostname,
                "platform": self._platform,
                "uptime_seconds": self._read_uptime_seconds(),
                "simulated": False,
                "cpu": {
                    "usage_percent": cpu_usage,
                    "logical_cores": self._logical_cores,
                    "physical_cores": self._physical_cores,
                    "model_name": self._cpu_model,
                    "frequency_mhz": cpu_freq,
                    "load_avg": load_avg,
                    "temperature_c": cpu_temp,
                    "temperature_sensor": cpu_sensor,
                    "history": list(self._cpu_history),
                },
                "memory": {
                    **memory,
                    "history": list(self._memory_history),
                },
                "disk": disk,
                "gpus": gpus,
                "gpu_probes": probes,
            }
            self._last_snapshot = snapshot
            self._last_collected_mono = now_mono
            return snapshot
