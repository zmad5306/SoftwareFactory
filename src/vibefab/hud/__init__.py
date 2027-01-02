"""Headless Thermalright Trofeo Vision 9.16" USB LCD HUD for VibeFab.

Designed for headless Ubuntu Server deployments with zero desktop environment
(no X11, Wayland, Qt, or browser required). Renders high-contrast 1920x462
telemetry frames with Pillow and streams them directly over USB bulk transfers
using the Thermalright LY / LY1 wire protocol (VID 0x0416, PID 0x5408 / 0x5409).
"""

from __future__ import annotations

from vibefab.hud.trofeo_usb import (
    DEFAULT_HEIGHT,
    DEFAULT_KEEPALIVE_SECONDS,
    DEFAULT_WIDTH,
    MAX_FRAME_BYTES,
    SUPPORTED_PIDS,
    TROFEO_PID_LY,
    TROFEO_PID_LY1,
    TROFEO_VENDOR_ID,
    TrofeoBusyError,
    TrofeoDeviceNotFoundError,
    TrofeoError,
    TrofeoHandshake,
    TrofeoHandshakeError,
    TrofeoLcdDriver,
    TrofeoPermissionError,
    TrofeoProbeResult,
    build_ly_chunks,
    encode_jpeg_for_panel,
    parse_handshake_response,
    probe_trofeo_devices,
)

__all__ = [
    "DEFAULT_HEIGHT",
    "DEFAULT_KEEPALIVE_SECONDS",
    "DEFAULT_WIDTH",
    "MAX_FRAME_BYTES",
    "SUPPORTED_PIDS",
    "TROFEO_PID_LY",
    "TROFEO_PID_LY1",
    "TROFEO_VENDOR_ID",
    "TrofeoBusyError",
    "TrofeoDeviceNotFoundError",
    "TrofeoError",
    "TrofeoHandshake",
    "TrofeoHandshakeError",
    "TrofeoLcdDriver",
    "TrofeoPermissionError",
    "TrofeoProbeResult",
    "build_ly_chunks",
    "encode_jpeg_for_panel",
    "parse_handshake_response",
    "probe_trofeo_devices",
]
