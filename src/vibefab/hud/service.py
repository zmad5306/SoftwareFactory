"""Background HUD streaming service, jumbotron carousel state, and Linux setup helpers."""

from __future__ import annotations

import io
import logging
import os
import shlex
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from vibefab.hud.collector import HudSnapshot, HudSnapshotSource
from vibefab.hud.renderer import (
    DEFAULT_JUMBOTRON_VIEWS,
    SINGLE_VIEWS,
    HudRenderer,
    JumbotronIndicator,
)
from vibefab.hud.trofeo_usb import (
    DEFAULT_HEIGHT,
    DEFAULT_KEEPALIVE_SECONDS,
    DEFAULT_WIDTH,
    TROFEO_PID_LY,
    TROFEO_PID_LY1,
    TROFEO_VENDOR_ID,
    TrofeoLcdDriver,
    encode_jpeg_for_panel,
)

logger = logging.getLogger(__name__)

UDEV_RULE_FILENAME = "99-vibefab-trofeo-lcd.rules"
UDEV_RULE_PATH = Path("/etc/udev/rules.d") / UDEV_RULE_FILENAME
SYSTEMD_SERVICE_FILENAME = "vibefab-hud.service"
SYSTEMD_SERVICE_PATH = Path("/etc/systemd/system") / SYSTEMD_SERVICE_FILENAME


def normalize_jumbotron_views(views: Sequence[str] | None) -> tuple[str, ...]:
    """Validate and deduplicate a sequence of HUD view names for jumbotron cycling."""
    if not views:
        return DEFAULT_JUMBOTRON_VIEWS
    cleaned: list[str] = []
    for raw in views:
        name = raw.strip().lower()
        if name == "all":
            for v in SINGLE_VIEWS:
                if v not in cleaned:
                    cleaned.append(v)
        elif name in SINGLE_VIEWS and name not in cleaned:
            cleaned.append(name)
    return tuple(cleaned) if cleaned else DEFAULT_JUMBOTRON_VIEWS


@dataclass
class HudRuntimeOptions:
    """Runtime options for ``HudService``."""

    vid: int = TROFEO_VENDOR_ID
    pid: int | None = None
    serial: str | None = None
    width: int = DEFAULT_WIDTH
    height: int = DEFAULT_HEIGHT
    rotate: int = 0
    fps: float = 1.5
    keepalive_seconds: float = DEFAULT_KEEPALIVE_SECONDS
    jpeg_quality: int = 85
    brightness: float = 1.0
    layout: str = "jumbotron"  # "jumbotron" or any single view name
    jumbotron_views: tuple[str, ...] = DEFAULT_JUMBOTRON_VIEWS
    jumbotron_interval_seconds: float = 12.0
    dry_run: bool = False
    preview_out: Path | None = None
    reconnect_initial_seconds: float = 1.0
    reconnect_max_seconds: float = 15.0


class HudService:
    """Manages headless rendering, jumbotron view cycling, USB keepalive, and auto-reconnect."""

    def __init__(
        self,
        collector: HudSnapshotSource,
        *,
        options: HudRuntimeOptions | None = None,
        driver: TrofeoLcdDriver | None = None,
    ) -> None:
        self._collector = collector
        self._options = options or HudRuntimeOptions()
        self._driver: TrofeoLcdDriver | None = driver

        self._jumbotron_views = normalize_jumbotron_views(self._options.jumbotron_views)
        self._jumbotron_interval = max(2.0, float(self._options.jumbotron_interval_seconds))
        self._jumbotron_enabled = self._options.layout == "jumbotron" and len(self._jumbotron_views) > 1
        self._pinned_view: str | None = (
            None
            if self._jumbotron_enabled
            else (
                self._options.layout
                if self._options.layout in SINGLE_VIEWS
                else self._jumbotron_views[0]
            )
        )
        self._view_index = 0
        self._view_switched_mono = time.monotonic()

        is_portrait = self._options.rotate in (90, 270)
        render_w = self._options.height if is_portrait else self._options.width
        render_h = self._options.width if is_portrait else self._options.height
        self._renderer = HudRenderer(
            width=render_w,
            height=render_h,
            layout=self._pinned_view or self._jumbotron_views[0],
            portrait=is_portrait,
        )

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._running = False
        self._connected = False
        self._device_usb_id: str | None = None
        self._device_variant: str | None = None
        self._device_pm: int | None = None
        self._device_sub: int | None = None
        self._resolution: tuple[int, int] = (self._options.width, self._options.height)
        self._frames_sent = 0
        self._frames_rendered = 0
        self._last_ack_ms: float | None = None
        self._last_error: str | None = None
        self._started_at: str | None = None
        self._last_frame_at: str | None = None
        self._last_png_bytes: bytes | None = None
        self._last_jpeg_bytes: bytes | None = None
        self._last_snapshot: HudSnapshot | None = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def _resolve_active_view_unlocked(
        self, now_mono: float
    ) -> tuple[str, JumbotronIndicator | None]:
        """Compute current view & jumbotron pager progress (advancing slide on interval)."""
        if not self._jumbotron_enabled or self._pinned_view is not None:
            view = self._pinned_view or self._jumbotron_views[0]
            return view, None

        elapsed = max(0.0, now_mono - self._view_switched_mono)
        if elapsed >= self._jumbotron_interval:
            steps = int(elapsed // self._jumbotron_interval)
            self._view_index = (self._view_index + steps) % len(self._jumbotron_views)
            self._view_switched_mono += steps * self._jumbotron_interval
            elapsed = max(0.0, now_mono - self._view_switched_mono)

        view = self._jumbotron_views[self._view_index]
        progress = min(1.0, elapsed / self._jumbotron_interval)
        return view, JumbotronIndicator(
            view_name=view,
            view_index=self._view_index,
            total_views=len(self._jumbotron_views),
            progress=progress,
        )

    def next_view(self) -> str:
        """Advance immediately to the next jumbotron slide (re-enabling cycling if paused)."""
        with self._lock:
            self._pinned_view = None
            self._jumbotron_enabled = len(self._jumbotron_views) > 1
            self._view_index = (self._view_index + 1) % len(self._jumbotron_views)
            self._view_switched_mono = time.monotonic()
            return self._jumbotron_views[self._view_index]

    def set_view(self, view: str) -> str:
        """Pin a single view (`cockpit`/`pipeline`/`queue`/`thermals`/`compact`) or resume `jumbotron`."""
        cleaned = view.strip().lower()
        with self._lock:
            if cleaned == "jumbotron":
                self._pinned_view = None
                self._jumbotron_enabled = len(self._jumbotron_views) > 1
                self._view_switched_mono = time.monotonic()
                return self._jumbotron_views[self._view_index]
            if cleaned not in SINGLE_VIEWS:
                raise ValueError(
                    f"Unknown HUD view '{view}'. Choose one of: jumbotron, {', '.join(SINGLE_VIEWS)}"
                )
            self._pinned_view = cleaned
            self._jumbotron_enabled = False
            if cleaned in self._jumbotron_views:
                self._view_index = self._jumbotron_views.index(cleaned)
            self._view_switched_mono = time.monotonic()
            return cleaned

    def get_status(self) -> dict[str, Any]:
        """Return a JSON-serializable status snapshot for CLI/API observability."""
        with self._lock:
            now_mono = time.monotonic()
            active_view, jb = self._resolve_active_view_unlocked(now_mono)
            secs_left = (
                round(max(0.0, self._jumbotron_interval * (1.0 - jb.progress)), 1)
                if jb is not None
                else None
            )
            return {
                "running": self._running,
                "connected": self._connected,
                "dry_run": self._options.dry_run,
                "device_usb_id": self._device_usb_id,
                "device_variant": self._device_variant,
                "device_pm": self._device_pm,
                "device_sub": self._device_sub,
                "resolution": {"width": self._resolution[0], "height": self._resolution[1]},
                "layout": "jumbotron" if self._jumbotron_enabled else active_view,
                "active_view": active_view,
                "jumbotron_enabled": self._jumbotron_enabled,
                "jumbotron_views": list(self._jumbotron_views),
                "jumbotron_interval_seconds": self._jumbotron_interval,
                "view_index": self._view_index,
                "seconds_until_next_view": secs_left,
                "rotate": self._options.rotate,
                "fps": self._options.fps,
                "keepalive_seconds": self._options.keepalive_seconds,
                "jpeg_quality": self._options.jpeg_quality,
                "brightness": self._options.brightness,
                "frames_rendered": self._frames_rendered,
                "frames_sent": self._frames_sent,
                "last_ack_ms": (
                    round(self._last_ack_ms, 2) if self._last_ack_ms is not None else None
                ),
                "last_error": self._last_error,
                "started_at": self._started_at,
                "last_frame_at": self._last_frame_at,
            }

    def get_latest_png(self, *, render_if_empty: bool = True) -> bytes:
        """Return the latest rendered PNG frame (rendering one on demand if needed)."""
        with self._lock:
            cached = self._last_png_bytes
        if cached is not None or not render_if_empty:
            return cached or b""
        png_bytes, _ = self.render_once()
        return png_bytes

    def render_once(self, *, now_mono: float | None = None) -> tuple[bytes, bytes]:
        """Collect one snapshot and render both PNG (preview) and panel-ready JPEG bytes."""
        snap = self._collector.collect()
        with self._lock:
            active_view, jb_indicator = self._resolve_active_view_unlocked(
                time.monotonic() if now_mono is None else now_mono
            )
        img = self._renderer.render(
            snap,
            view_override=active_view,
            jumbotron=jb_indicator,
        )

        png_buf = io.BytesIO()
        img.save(png_buf, format="PNG")
        png_bytes = png_buf.getvalue()

        jpeg_bytes = encode_jpeg_for_panel(
            img,
            quality=self._options.jpeg_quality,
            rotate=self._options.rotate,
            brightness=self._options.brightness,
        )

        now_iso = datetime.now(UTC).isoformat()
        with self._lock:
            self._last_snapshot = snap
            self._last_png_bytes = png_bytes
            self._last_jpeg_bytes = jpeg_bytes
            self._frames_rendered += 1
            self._last_frame_at = now_iso

        if self._options.preview_out is not None:
            self._write_preview_atomic(self._options.preview_out, png_bytes)

        return png_bytes, jpeg_bytes

    @staticmethod
    def _write_preview_atomic(target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)

    def start(self) -> None:
        """Start the background HUD rendering & USB transmission thread."""
        with self._lock:
            if self._running:
                return
            self._stop_event.clear()
            self._running = True
            self._started_at = datetime.now(UTC).isoformat()
            self._view_switched_mono = time.monotonic()
            self._last_error = None
            self._thread = threading.Thread(
                target=self._run_loop,
                name="vibefab-hud",
                daemon=True,
            )
            self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        """Stop the background loop and release the USB interface cleanly."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            self._running = False
            self._connected = False
            self._thread = None
        self._close_driver()

    def run_forever(self) -> None:
        """Run the HUD loop synchronously in the calling thread until stopped or interrupted."""
        with self._lock:
            self._stop_event.clear()
            self._running = True
            self._started_at = datetime.now(UTC).isoformat()
            self._view_switched_mono = time.monotonic()
            self._last_error = None
        try:
            self._run_loop()
        except KeyboardInterrupt:
            logger.info("VibeFab HUD interrupted by user; shutting down cleanly.")
        finally:
            with self._lock:
                self._running = False
                self._connected = False
            self._close_driver()

    def _ensure_driver(self) -> TrofeoLcdDriver:
        if self._driver is None:
            self._driver = TrofeoLcdDriver(
                vid=self._options.vid,
                pid=self._options.pid,
                serial=self._options.serial,
            )
        return self._driver

    def _close_driver(self) -> None:
        if self._driver is not None:
            try:
                self._driver.close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ignoring error while closing Trofeo LCD driver: %s", exc)

    def _run_loop(self) -> None:
        render_interval = 1.0 / max(0.2, min(10.0, float(self._options.fps)))
        keepalive_interval = max(0.25, min(2.0, float(self._options.keepalive_seconds)))
        backoff = max(0.5, self._options.reconnect_initial_seconds)

        last_render_mono = 0.0
        last_send_mono = 0.0
        next_connect_mono = 0.0
        cached_jpeg: bytes | None = None

        while not self._stop_event.is_set():
            now_mono = time.monotonic()

            # 1. Connect to USB display if needed (unless dry_run)
            if not self._options.dry_run:
                driver = self._ensure_driver()
                if not driver.connected and now_mono >= next_connect_mono:
                    try:
                        hs = driver.connect()
                        with self._lock:
                            self._connected = True
                            self._device_usb_id = f"{hs.vid:04x}:{hs.pid:04x}"
                            self._device_variant = hs.variant
                            self._device_pm = hs.pm
                            self._device_sub = hs.sub
                            self._last_error = None
                        backoff = max(0.5, self._options.reconnect_initial_seconds)
                    except Exception as exc:  # noqa: BLE001
                        err_msg = str(exc)
                        with self._lock:
                            self._connected = False
                            self._last_error = err_msg
                        logger.warning(
                            "Trofeo LCD connect failed (%s); retrying in %.1fs",
                            err_msg,
                            backoff,
                        )
                        next_connect_mono = time.monotonic() + backoff
                        backoff = min(self._options.reconnect_max_seconds, backoff * 2.0)

            # 2. Render fresh HUD frame on render_interval
            should_render = (cached_jpeg is None) or (
                (now_mono - last_render_mono) >= render_interval
            )
            if should_render:
                try:
                    _, cached_jpeg = self.render_once()
                    last_render_mono = time.monotonic()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("HUD frame render failed: %s", exc)
                    with self._lock:
                        self._last_error = f"Render failed: {exc}"

            # 3. Push frame to USB LCD (new frame OR keepalive before 2-3s firmware timeout)
            if not self._options.dry_run and cached_jpeg is not None:
                driver = self._ensure_driver()
                if driver.connected:
                    send_due = should_render or (
                        (time.monotonic() - last_send_mono) >= keepalive_interval
                    )
                    if send_due:
                        try:
                            ack_ms = driver.send_jpeg(cached_jpeg)
                            last_send_mono = time.monotonic()
                            with self._lock:
                                self._frames_sent += 1
                                self._last_ack_ms = ack_ms
                                self._last_error = None
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("Trofeo LCD send failed (%s); reconnecting...", exc)
                            with self._lock:
                                self._connected = False
                                self._last_error = str(exc)
                            self._close_driver()
                            next_connect_mono = time.monotonic() + backoff
                            backoff = min(self._options.reconnect_max_seconds, backoff * 2.0)

            wake_in = min(render_interval, keepalive_interval)
            elapsed = time.monotonic() - now_mono
            sleep_for = max(0.05, wake_in - elapsed)
            self._stop_event.wait(timeout=sleep_for)


def render_udev_rules() -> str:
    """Return Linux udev rules granting non-root USB access to Thermalright LY/LY1 LCDs."""
    return (
        "# Thermalright Trofeo Vision 9.16\" LCD (LY & LY1 USB Bulk protocol)\n"
        "# Installed by `vibefab hud setup-linux` for headless Ubuntu Server access.\n"
        f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{TROFEO_VENDOR_ID:04x}", '
        f'ATTR{{idProduct}}=="{TROFEO_PID_LY:04x}", MODE="0666", TAG+="uaccess"\n'
        f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{TROFEO_VENDOR_ID:04x}", '
        f'ATTR{{idProduct}}=="{TROFEO_PID_LY1:04x}", MODE="0666", TAG+="uaccess"\n'
    )


def render_systemd_unit(
    *,
    user: str | None = None,
    vibefab_bin: str | None = None,
    working_dir: Path | None = None,
    api_url: str | None = "http://127.0.0.1:8420",
    config_path: Path | None = None,
    rotate: int = 0,
    fps: float = 1.5,
    layout: str = "jumbotron",
    views: str | None = None,
    cycle_seconds: float = 12.0,
    brightness: float = 1.0,
) -> str:
    """Return a headless systemd service unit for running ``vibefab hud run`` on boot."""
    resolved_user = user or os.environ.get("SUDO_USER") or os.environ.get("USER") or "ubuntu"
    resolved_bin = vibefab_bin or str(Path(sys.executable).parent / "vibefab")
    resolved_cwd = str((working_dir or Path.cwd()).resolve())

    args = [resolved_bin, "hud", "run"]
    if api_url:
        args.extend(["--api-url", api_url])
    elif config_path is not None:
        args.extend(["--config", str(config_path.resolve())])
    if rotate:
        args.extend(["--rotate", str(rotate)])
    if fps != 1.5:
        args.extend(["--fps", f"{fps:.2f}"])
    if layout != "jumbotron":
        args.extend(["--layout", layout])
    if views:
        args.extend(["--views", views])
    if cycle_seconds != 12.0:
        args.extend(["--cycle-seconds", f"{cycle_seconds:.1f}"])
    if brightness < 0.999:
        args.extend(["--brightness", f"{brightness:.2f}"])

    exec_start = " ".join(shlex.quote(a) for a in args)
    return (
        "[Unit]\n"
        'Description=VibeFab SoftwareFactory USB LCD HUD (Thermalright Trofeo Vision 9.16")\n'
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"User={resolved_user}\n"
        f"WorkingDirectory={resolved_cwd}\n"
        f"ExecStart={exec_start}\n"
        "Restart=always\n"
        "RestartSec=3\n"
        "Environment=PYTHONUNBUFFERED=1\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
