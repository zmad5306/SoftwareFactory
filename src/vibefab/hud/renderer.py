"""Pure-Pillow headless ultrawide HUD renderer for Thermalright Trofeo Vision 9.16" LCD.

Renders crisp 1920x462 (or custom) telemetry dashboards with zero desktop
environment, X11, Wayland, Qt, or browser dependencies.

Supports five dedicated views that can either be pinned individually or cycled
automatically in ``jumbotron`` mode:
- ``cockpit``  : 3-zone master overview (Active Pipeline | Queue & KPIs | Thermals)
- ``pipeline`` : Full-width mission control spotlight on active workers & 8-phase stepper
- ``queue``    : Full-width Kanban counters, 30d delivery scorecard, and expanded recent runs
- ``thermals`` : Full-width master CPU / GPU / VRAM / RAM / Disk telemetry & sparklines
- ``compact``  : High-visibility server-room giant numerals readable from across the room
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from vibefab.hud.collector import HudActiveRun, HudGpuStats, HudRecentRun, HudSnapshot
from vibefab.hud.trofeo_usb import DEFAULT_HEIGHT, DEFAULT_WIDTH, TrofeoDependencyError

if TYPE_CHECKING:
    from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

SINGLE_VIEWS: tuple[str, ...] = ("cockpit", "pipeline", "queue", "thermals", "compact")
DEFAULT_JUMBOTRON_VIEWS: tuple[str, ...] = ("cockpit", "pipeline", "queue", "thermals")
VALID_LAYOUTS: tuple[str, ...] = ("jumbotron", *SINGLE_VIEWS)

_VIEW_LABELS: dict[str, str] = {
    "cockpit": "COCKPIT",
    "pipeline": "PIPELINE",
    "queue": "QUEUE & KPI",
    "thermals": "THERMALS",
    "compact": "COMPACT",
}

# Obsidian cockpit color palette
BG_COLOR = (7, 11, 20)
HEADER_BG = (11, 17, 30)
CARD_BG = (15, 23, 42)
CARD_INNER_BG = (22, 32, 51)
BORDER_COLOR = (30, 41, 59)
BORDER_BRIGHT = (51, 65, 85)

TEXT_PRIMARY = (248, 250, 252)
TEXT_SECONDARY = (148, 163, 184)
TEXT_MUTED = (100, 116, 139)

EMERALD = (16, 185, 129)
EMERALD_DIM = (16, 72, 58)
CYAN = (6, 182, 212)
CYAN_DIM = (14, 72, 92)
SKY = (56, 189, 248)
SKY_DIM = (18, 48, 74)
AMBER = (245, 158, 11)
AMBER_DIM = (92, 62, 16)
ROSE = (244, 63, 94)
ROSE_DIM = (96, 28, 44)
VIOLET = (167, 139, 250)
VIOLET_DIM = (58, 42, 96)
SLATE_BAR = (30, 41, 59)

# Ordered 8-phase pipeline labels for the stepper widget.
_PIPELINE_PHASES: tuple[tuple[str, str], ...] = (
    ("plan", "PLAN"),
    ("build", "BUILD"),
    ("verify", "VERIFY"),
    ("review", "REVIEW"),
    ("security", "SEC"),
    ("publish", "PUB"),
    ("uat", "UAT"),
    ("merge", "MERGE"),
)

# Map granular runtime phase/stage names onto the 8 canonical stepper buckets.
_PHASE_ALIASES: dict[str, int] = {
    "init": 0,
    "workspace_prep": 0,
    "plan": 0,
    "planning": 0,
    "route": 0,
    "build": 1,
    "building": 1,
    "implement": 1,
    "dev": 1,
    "rework": 1,
    "fallback": 1,
    "verify": 2,
    "verification": 2,
    "qa": 2,
    "test": 2,
    "ui_verify": 2,
    "ui_verification": 2,
    "review": 3,
    "code_review": 3,
    "security": 4,
    "adversarial_security": 4,
    "publish": 5,
    "pr": 5,
    "uat": 6,
    "external_uat": 6,
    "merge": 7,
    "merged": 7,
    "done": 7,
}

_SANS_BOLD_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
)

_SANS_REGULAR_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-R.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
)

_MONO_BOLD_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    "/usr/share/fonts/truetype/ubuntu/UbuntuMono-B.ttf",
    "/usr/share/fonts/truetype/freefont/FreeMonoBold.ttf",
    "/usr/share/fonts/TTF/DejaVuSansMono-Bold.ttf",
)

_MONO_REGULAR_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    "/usr/share/fonts/truetype/ubuntu/UbuntuMono-R.ttf",
    "/usr/share/fonts/truetype/freefont/FreeMono.ttf",
    "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
)


@dataclass(frozen=True)
class JumbotronIndicator:
    """Optional carousel metadata drawn in the header during jumbotron cycling."""

    view_name: str
    view_index: int
    total_views: int
    progress: float  # 0.0 -> 1.0 dwell progress toward next slide


def _require_pil() -> tuple[object, object, object]:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as exc:
        raise TrofeoDependencyError(
            "Pillow is required to render the VibeFab HUD. Install with: pip install 'vibefab[hud]'"
        ) from exc
    return Image, ImageDraw, ImageFont


@lru_cache(maxsize=64)
def _resolve_font_path(family: str) -> str | None:
    candidates = {
        "sans_bold": _SANS_BOLD_CANDIDATES,
        "sans": _SANS_REGULAR_CANDIDATES,
        "mono_bold": _MONO_BOLD_CANDIDATES,
        "mono": _MONO_REGULAR_CANDIDATES,
    }.get(family, _SANS_REGULAR_CANDIDATES)
    for path in candidates:
        if Path(path).is_file():
            return path
    return None


@lru_cache(maxsize=128)
def _get_font(family: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    from PIL import ImageFont

    font_path = _resolve_font_path(family)
    if font_path is not None:
        try:
            return ImageFont.truetype(font_path, size=size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _text_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> int:
    bbox = draw.textbbox((0, 0), text, font=font)
    return int(bbox[2] - bbox[0])


def _truncate_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> str:
    if not text or max_width <= 0:
        return ""
    if _text_width(draw, text, font) <= max_width:
        return text
    ellipsis = "..."
    ell_w = _text_width(draw, ellipsis, font)
    if ell_w >= max_width:
        return ""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _text_width(draw, text[:mid], font) + ell_w <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + ellipsis


def _temp_color(temp_c: float | None) -> tuple[int, int, int]:
    if temp_c is None:
        return TEXT_MUTED
    if temp_c >= 82.0:
        return ROSE
    if temp_c >= 68.0:
        return AMBER
    return EMERALD


def _usage_color(pct: float | None) -> tuple[int, int, int]:
    if pct is None:
        return TEXT_MUTED
    if pct >= 90.0:
        return ROSE
    if pct >= 75.0:
        return AMBER
    return CYAN


def _status_style(status: str) -> tuple[str, tuple[int, int, int], tuple[int, int, int]]:
    s = status.lower()
    if s in {"running", "in_progress"}:
        return "RUNNING", EMERALD, EMERALD_DIM
    if s == "paused":
        return "PAUSED", AMBER, AMBER_DIM
    if s == "offline":
        return "OFFLINE", ROSE, ROSE_DIM
    if s in {"blocked", "needs_human", "failed", "error", "critical"}:
        return s.upper().replace("_", " "), ROSE, ROSE_DIM
    if s in {"ready_for_merge", "merged", "done"}:
        return "MERGED" if s in {"merged", "done"} else "READY PR", EMERALD, EMERALD_DIM
    if s == "warning":
        return "WARN", AMBER, AMBER_DIM
    return "IDLE", SKY, SKY_DIM


def _format_uptime(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "--"
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d {hours:02d}h"
    if hours > 0:
        return f"{hours}h {mins:02d}m"
    return f"{mins}m"


def _format_elapsed(started_at: str) -> str:
    if not started_at:
        return "--"
    try:
        dt = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        secs = max(0, int((datetime.now(UTC) - dt).total_seconds()))
        mins, rem = divmod(secs, 60)
        hours, mins = divmod(mins, 60)
        if hours > 0:
            return f"{hours}h {mins:02d}m"
        return f"{mins:02d}m {rem:02d}s"
    except Exception:
        return "--"


def _format_tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.2f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def _format_bytes_gb(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "--"
    gb = num_bytes / (1024.0**3)
    if gb >= 100:
        return f"{gb:.0f}G"
    return f"{gb:.1f}G"


def _format_mb_gb(mb: float | None) -> str:
    if mb is None:
        return "--"
    gb = mb / 1024.0
    return f"{gb:.1f}G"


def _compact_gpu_name(name: str) -> str:
    cleaned = name
    for prefix in (
        "NVIDIA GeForce ",
        "NVIDIA ",
        "AMD Radeon ",
        "AMD ",
        "Advanced Micro Devices ",
    ):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    return cleaned.strip() or name


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    *,
    fg: tuple[int, int, int],
    bg: tuple[int, int, int],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    pad_x: int = 12,
    height: int = 28,
    dot: bool = False,
) -> int:
    tw = _text_width(draw, text, font)
    dot_space = 16 if dot else 0
    w = tw + pad_x * 2 + dot_space
    draw.rounded_rectangle(
        (x, y, x + w, y + height),
        radius=height // 2,
        fill=bg,
        outline=fg,
        width=1,
    )
    tx = x + pad_x
    if dot:
        cy = y + height // 2
        draw.ellipse((tx, cy - 4, tx + 8, cy + 4), fill=fg)
        tx += 16
    bbox = draw.textbbox((0, 0), text, font=font)
    th = bbox[3] - bbox[1]
    ty = y + (height - th) // 2 - bbox[1]
    draw.text((tx, ty), text, font=font, fill=fg)
    return w


def _draw_checkmark(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    *,
    color: tuple[int, int, int],
    size: int = 6,
) -> None:
    """Draw a crisp vector checkmark centered around (cx, cy)."""
    pts = [
        (cx - size, cy),
        (cx - size // 3, cy + size - 1),
        (cx + size, cy - size + 1),
    ]
    draw.line(pts, fill=color, width=2, joint="curve")


def _draw_progress_bar(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    pct: float | None,
    *,
    fill_color: tuple[int, int, int],
    track_color: tuple[int, int, int] = SLATE_BAR,
) -> None:
    radius = max(2, h // 2)
    draw.rounded_rectangle((x, y, x + w, y + h), radius=radius, fill=track_color)
    if pct is None or pct <= 0.0:
        return
    clamped = max(0.0, min(100.0, pct))
    fill_w = max(h, int(w * (clamped / 100.0)))
    fill_w = min(w, fill_w)
    draw.rounded_rectangle((x, y, x + fill_w, y + h), radius=radius, fill=fill_color)


def _draw_sparkline(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    values: tuple[float, ...],
    *,
    color: tuple[int, int, int],
    max_val: float = 100.0,
) -> None:
    draw.rounded_rectangle(
        (x, y, x + w, y + h),
        radius=6,
        fill=BG_COLOR,
        outline=BORDER_COLOR,
        width=1,
    )
    mid_y = y + h // 2
    draw.line((x + 4, mid_y, x + w - 4, mid_y), fill=(22, 32, 51), width=1)
    if len(values) < 2:
        return
    pts: list[tuple[int, int]] = []
    n = len(values)
    inner_w = max(1, w - 10)
    inner_h = max(1, h - 10)
    for i, val in enumerate(values):
        clamped = max(0.0, min(max_val, val))
        px = x + 5 + int((i / (n - 1)) * inner_w)
        py = y + h - 5 - int((clamped / max_val) * inner_h)
        pts.append((px, py))
    draw.line(pts, fill=color, width=2, joint="curve")
    last_x, last_y = pts[-1]
    draw.ellipse((last_x - 3, last_y - 3, last_x + 3, last_y + 3), fill=color)


def _draw_card(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    accent: tuple[int, int, int] | None = None,
    bg: tuple[int, int, int] = CARD_BG,
) -> None:
    draw.rounded_rectangle(
        (x, y, x + w, y + h),
        radius=12,
        fill=bg,
        outline=BORDER_COLOR,
        width=1,
    )
    if accent is not None:
        draw.rounded_rectangle((x + 12, y, x + w - 12, y + 3), radius=1, fill=accent)


class HudRenderer:
    """Headless Pillow renderer producing 1920x462 landscape or 462x1920 portrait HUD frames."""

    def __init__(
        self,
        *,
        width: int = DEFAULT_WIDTH,
        height: int = DEFAULT_HEIGHT,
        layout: str = "cockpit",
        portrait: bool | None = None,
    ) -> None:
        self.width = max(240, int(width))
        self.height = max(240, int(height))
        self.layout = layout if layout in SINGLE_VIEWS else "cockpit"
        self.portrait = (self.height > self.width) if portrait is None else bool(portrait)

    def render(
        self,
        snapshot: HudSnapshot,
        *,
        now: datetime | None = None,
        view_override: str | None = None,
        jumbotron: JumbotronIndicator | None = None,
    ) -> Image.Image:
        """Render one HUD frame for ``snapshot`` as an RGB Pillow ``Image``."""
        _require_pil()
        from PIL import Image, ImageDraw

        active_view = (
            view_override
            if view_override in SINGLE_VIEWS
            else self.layout
        )
        clock_dt = now or datetime.now()

        if self.portrait:
            from vibefab.hud.portrait_renderer import render_portrait_frame

            img = render_portrait_frame(
                snapshot,
                active_view=active_view,
                clock_dt=clock_dt,
                jumbotron=jumbotron,
            )
            target_size = (
                (self.width, self.height)
                if self.height > self.width
                else (self.height, self.width)
            )
            if img.size != target_size:
                img = img.resize(target_size, Image.Resampling.LANCZOS)
            return img

        base_w, base_h = DEFAULT_WIDTH, DEFAULT_HEIGHT
        img = Image.new("RGB", (base_w, base_h), BG_COLOR)
        draw = ImageDraw.Draw(img)

        self._draw_header(draw, snapshot, clock_dt, base_w, jumbotron=jumbotron)

        if active_view == "compact":
            self._draw_compact_body(draw, snapshot, base_w, base_h)
        elif active_view == "pipeline":
            self._draw_pipeline_spotlight_body(draw, snapshot, base_w, base_h)
        elif active_view == "queue":
            self._draw_queue_spotlight_body(draw, snapshot, base_w, base_h)
        elif active_view == "thermals":
            self._draw_thermals_spotlight_body(draw, snapshot, base_w, base_h)
        else:
            self._draw_cockpit_body(draw, snapshot, base_w, base_h)

        if (self.width, self.height) != (base_w, base_h):
            img = img.resize((self.width, self.height), Image.Resampling.LANCZOS)
        return img

    # ------------------------------------------------------------------
    # Top Status Header (y=0..56) + Jumbotron Pager & Progress Hairline
    # ------------------------------------------------------------------

    def _draw_header(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        clock_dt: datetime,
        w: int,
        *,
        jumbotron: JumbotronIndicator | None = None,
    ) -> None:
        draw.rectangle((0, 0, w, 56), fill=HEADER_BG)
        draw.line((0, 56, w, 56), fill=BORDER_BRIGHT, width=1)

        # Left brand accent + wordmark
        draw.rounded_rectangle((16, 12, 22, 44), radius=3, fill=CYAN)
        f_brand = _get_font("sans_bold", 24)
        f_pill = _get_font("sans_bold", 14)
        f_repo = _get_font("mono_bold", 18)
        f_meta = _get_font("sans", 15)
        f_clock = _get_font("mono_bold", 24)

        draw.text((32, 14), "VIBEFAB", font=f_brand, fill=TEXT_PRIMARY)

        status_label, status_fg, status_bg = _status_style(snap.worker_state)
        x = 160
        x += (
            _draw_pill(
                draw,
                x,
                14,
                status_label,
                fg=status_fg,
                bg=status_bg,
                font=f_pill,
                dot=True,
            )
            + 14
        )

        repo_text = snap.target_repo or "no-repo-configured"
        repo_truncated = _truncate_text(draw, repo_text, f_repo, 360)
        draw.text((x, 18), repo_truncated, font=f_repo, fill=TEXT_PRIMARY)
        x += _text_width(draw, repo_truncated, f_repo) + 12

        profile_text = snap.active_profile.upper()
        if snap.source_mode == "demo":
            profile_text = f"{profile_text} · DEMO"
        _draw_pill(
            draw,
            x,
            15,
            profile_text,
            fg=VIOLET,
            bg=VIOLET_DIM,
            font=_get_font("sans_bold", 13),
            pad_x=10,
            height=26,
        )

        # Center jumbotron slide pager (dots + slide label) when cycling
        if jumbotron is not None and jumbotron.total_views > 1:
            self._draw_jumbotron_pager(draw, jumbotron, w)

        # Right side: Clock + Uptime + Host + Health + Daemon
        clock_str = clock_dt.strftime("%H:%M:%S")
        clock_w = _text_width(draw, clock_str, f_clock)
        rx = w - 20 - clock_w
        draw.text((rx, 14), clock_str, font=f_clock, fill=TEXT_PRIMARY)

        up_str = f"{snap.hostname}  UP {_format_uptime(snap.uptime_seconds)}"
        up_str = _truncate_text(draw, up_str, f_meta, 240)
        up_w = _text_width(draw, up_str, f_meta)
        rx -= up_w + 20
        draw.text((rx, 20), up_str, font=f_meta, fill=TEXT_SECONDARY)

        # Health pill
        h_status = snap.health_status.lower()
        if h_status == "critical":
            h_lbl, h_fg, h_bg = f"CRIT ({snap.health_alert_count})", ROSE, ROSE_DIM
        elif h_status == "warning":
            h_lbl, h_fg, h_bg = f"WARN ({snap.health_alert_count})", AMBER, AMBER_DIM
        else:
            h_lbl, h_fg, h_bg = "HEALTH OK", EMERALD, EMERALD_DIM
        h_w = _text_width(draw, h_lbl, f_pill) + 24
        rx -= h_w + 12
        _draw_pill(draw, rx, 14, h_lbl, fg=h_fg, bg=h_bg, font=f_pill)

        # Daemon pill
        d_lbl = "DAEMON ON" if snap.daemon_running else "DAEMON OFF"
        d_fg = CYAN if snap.daemon_running else TEXT_MUTED
        d_bg = CYAN_DIM if snap.daemon_running else CARD_INNER_BG
        d_w = _text_width(draw, d_lbl, f_pill) + 24
        rx -= d_w + 10
        _draw_pill(draw, rx, 14, d_lbl, fg=d_fg, bg=d_bg, font=f_pill)

        # Razor-thin 2px jumbotron dwell progress hairline across the bottom of the header
        if jumbotron is not None and jumbotron.total_views > 1:
            prog = max(0.0, min(1.0, jumbotron.progress))
            bar_w = int(w * prog)
            if bar_w > 0:
                draw.rectangle((0, 55, bar_w, 57), fill=CYAN)

    def _draw_jumbotron_pager(
        self,
        draw: ImageDraw.ImageDraw,
        jb: JumbotronIndicator,
        w: int,
    ) -> None:
        f_lbl = _get_font("sans_bold", 13)
        label = _VIEW_LABELS.get(jb.view_name, jb.view_name.upper())
        tw = _text_width(draw, label, f_lbl)

        dot_slot = 14
        dots_w = jb.total_views * dot_slot - 4
        pill_w = dots_w + 14 + tw + 24
        px = (w - pill_w) // 2 + 30
        py = 14
        ph = 28

        draw.rounded_rectangle(
            (px, py, px + pill_w, py + ph),
            radius=ph // 2,
            fill=CARD_INNER_BG,
            outline=BORDER_BRIGHT,
            width=1,
        )
        dx = px + 12
        cy = py + ph // 2
        for i in range(jb.total_views):
            if i == jb.view_index:
                draw.rounded_rectangle((dx, cy - 4, dx + 10, cy + 4), radius=4, fill=CYAN)
                dx += dot_slot
            else:
                draw.ellipse((dx + 1, cy - 3, dx + 7, cy + 3), fill=TEXT_MUTED)
                dx += dot_slot

        tx = dx + 6
        bbox = draw.textbbox((0, 0), label, font=f_lbl)
        th = bbox[3] - bbox[1]
        ty = py + (ph - th) // 2 - bbox[1]
        draw.text((tx, ty), label, font=f_lbl, fill=TEXT_PRIMARY)

    # ------------------------------------------------------------------
    # View 1: Cockpit Layout (3-Zone Master Dashboard)
    # ------------------------------------------------------------------

    def _draw_cockpit_body(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        w: int,
        h: int,
    ) -> None:
        top = 68
        body_h = h - top - 14  # 380px

        self._draw_pipeline_zone(draw, snap, x=16, y=top, w=640, h=body_h)
        self._draw_queue_zone(draw, snap, x=672, y=top, w=576, h=body_h)
        self._draw_hardware_zone(draw, snap, x=1264, y=top, w=w - 1280, h=body_h)

    # ------------------------------------------------------------------
    # View 2: Pipeline Spotlight (Full-Width Mission Control)
    # ------------------------------------------------------------------

    def _draw_pipeline_spotlight_body(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        w: int,
        h: int,
    ) -> None:
        top = 68
        body_h = h - top - 14  # 380px

        # Left 2/3: Wide Mission Control active pipeline (1240px)
        left_w = 1236
        _draw_card(
            draw,
            16,
            top,
            left_w,
            body_h,
            accent=EMERALD if snap.active_runs else (AMBER if snap.paused else SKY),
        )
        f_sec = _get_font("sans_bold", 15)
        f_sub = _get_font("mono_bold", 15)
        draw.text((34, top + 14), "PIPELINE MISSION CONTROL", font=f_sec, fill=TEXT_SECONDARY)
        slot_txt = f"{len(snap.active_runs)}/{snap.max_parallel} ACTIVE WORKERS"
        sw = _text_width(draw, slot_txt, f_sub)
        draw.text(
            (16 + left_w - 18 - sw, top + 14),
            slot_txt,
            font=f_sub,
            fill=CYAN if snap.active_runs else TEXT_MUTED,
        )
        draw.line((32, top + 42, 16 + left_w - 16, top + 42), fill=BORDER_COLOR, width=1)

        ix, iy, iw, ih = 34, top + 54, left_w - 36, body_h - 68
        if not snap.active_runs:
            self._draw_idle_pipeline(draw, snap, x=ix, y=iy, w=iw, h=ih)
        elif len(snap.active_runs) == 1:
            run = snap.active_runs[0]
            f_num = _get_font("mono_bold", 34)
            f_title = _get_font("sans_bold", 26)
            f_action = _get_font("sans", 19)
            f_pill = _get_font("sans_bold", 14)

            num_txt = f"#{run.issue_number}"
            draw.text((ix, iy), num_txt, font=f_num, fill=CYAN)
            nw = _text_width(draw, num_txt, f_num)
            title = _truncate_text(draw, run.issue_title or "Untitled issue", f_title, iw - nw - 20)
            draw.text((ix + nw + 16, iy + 4), title, font=f_title, fill=TEXT_PRIMARY)

            action = _truncate_text(
                draw, run.current_action or f"Executing phase: {run.current_phase}", f_action, iw
            )
            draw.text((ix, iy + 46), action, font=f_action, fill=TEXT_SECONDARY)

            # Tier / Model / Rework / Streaming pills
            py = iy + 82
            px = ix
            tier_fg = VIOLET if run.active_tier == "frontier" else EMERALD
            tier_bg = VIOLET_DIM if run.active_tier == "frontier" else EMERALD_DIM
            m_lbl = f"{run.active_tier.upper()} · {run.active_model or 'default'}"
            px += _draw_pill(draw, px, py, m_lbl, fg=tier_fg, bg=tier_bg, font=f_pill, height=28) + 12
            if run.rework_cycles > 0:
                rw_lbl = f"REWORK {run.rework_cycles}/{max(1, run.max_rework_cycles)}"
                px += _draw_pill(draw, px, py, rw_lbl, fg=AMBER, bg=AMBER_DIM, font=f_pill, height=28) + 12
            if run.streaming_state == "generating":
                _draw_pill(
                    draw, px, py, "GENERATING TOKENS", fg=CYAN, bg=CYAN_DIM, font=f_pill, height=28, dot=True
                )

            # Full-width 8-phase stepper
            self._draw_phase_stepper(draw, run, x=ix, y=iy + 126, w=iw, pill_h=68)

            # Wide 5-tile live run metrics strip
            box_y = iy + ih - 100
            box_h = 94
            gap = 12
            box_w = (iw - gap * 4) // 5
            tps = run.current_tps if run.current_tps > 0 else run.avg_tps
            step_str = f"{run.current_step}/{run.max_steps}" if run.max_steps else str(run.current_step)
            tiles = [
                ("ACTIVE STEP", step_str, run.current_phase.upper(), SKY),
                ("LIVE SPEED", f"{tps:.1f}" if tps > 0 else "--", "tokens / sec", CYAN),
                ("AVG SPEED", f"{run.avg_tps:.1f}" if run.avg_tps > 0 else "--", "run average", EMERALD),
                ("TOKENS USED", _format_tokens(run.total_tokens), "prompt + gen", TEXT_PRIMARY),
                ("ELAPSED", _format_elapsed(run.started_at), f"${run.estimated_cost_usd:.3f} cost", VIOLET),
            ]
            f_bl = _get_font("sans_bold", 12)
            f_bv = _get_font("mono_bold", 26)
            f_bs = _get_font("sans", 13)
            for i, (lbl, val, sub, col) in enumerate(tiles):
                bx = ix + i * (box_w + gap)
                draw.rounded_rectangle(
                    (bx, box_y, bx + box_w, box_y + box_h),
                    radius=9,
                    fill=CARD_INNER_BG,
                    outline=BORDER_COLOR,
                    width=1,
                )
                draw.text((bx + 14, box_y + 10), lbl, font=f_bl, fill=TEXT_MUTED)
                draw.text((bx + 14, box_y + 32), val, font=f_bv, fill=col)
                draw.text((bx + 14, box_y + 68), sub, font=f_bs, fill=TEXT_SECONDARY)
        else:
            self._draw_parallel_active_runs(draw, snap.active_runs, x=ix, y=iy, w=iw, h=ih)

        # Right 1/3: Live Compute & Recent Runs Rail (636px)
        rx = 16 + left_w + 16
        rail_box_w = w - rx - 16
        _draw_card(draw, rx, top, rail_box_w, body_h, accent=CYAN)
        draw.text((rx + 18, top + 14), "COMPUTE & RECENT ACTIVITY", font=f_sec, fill=TEXT_SECONDARY)
        draw.line((rx + 16, top + 42, rx + rail_box_w - 16, top + 42), fill=BORDER_COLOR, width=1)

        # Compact thermal strip inside right rail
        gpu = snap.gpus[0] if snap.gpus else None
        rail_x = rx + 16
        rail_w = rail_box_w - 32
        mini_gap = 10
        mini_w = (rail_w - mini_gap * 2) // 3
        mini_y = top + 54
        mini_h = 84
        mini_items = [
            (
                "CPU",
                f"{snap.cpu_temp_c:.0f}°C" if snap.cpu_temp_c is not None else "--°C",
                f"{snap.cpu_usage_percent:.0f}% load" if snap.cpu_usage_percent is not None else "--",
                _temp_color(snap.cpu_temp_c),
            ),
            (
                "GPU",
                f"{gpu.temperature_c:.0f}°C" if (gpu and gpu.temperature_c is not None) else "--°C",
                f"{gpu.utilization_percent:.0f}% util" if (gpu and gpu.utilization_percent is not None) else "no gpu",
                _temp_color(gpu.temperature_c if gpu else None),
            ),
            (
                "VRAM",
                f"{gpu.vram_percent:.0f}%" if (gpu and gpu.vram_percent is not None) else "--",
                f"{_format_mb_gb(gpu.memory_used_mb)}/{_format_mb_gb(gpu.memory_total_mb)}"
                if (gpu and gpu.memory_total_mb)
                else f"RAM {snap.mem_usage_percent:.0f}%" if snap.mem_usage_percent is not None else "--",
                VIOLET,
            ),
        ]
        for i, (lbl, val, sub, col) in enumerate(mini_items):
            mx = rail_x + i * (mini_w + mini_gap)
            draw.rounded_rectangle(
                (mx, mini_y, mx + mini_w, mini_y + mini_h),
                radius=9,
                fill=CARD_INNER_BG,
                outline=BORDER_COLOR,
                width=1,
            )
            draw.text((mx + 12, mini_y + 8), lbl, font=_get_font("sans_bold", 12), fill=TEXT_MUTED)
            draw.text((mx + 12, mini_y + 28), val, font=_get_font("mono_bold", 26), fill=col)
            draw.text((mx + 12, mini_y + 60), sub, font=_get_font("sans", 12), fill=TEXT_SECONDARY)

        # Recent runs list below
        feed_y = mini_y + mini_h + 18
        draw.text((rail_x, feed_y), "RECENT RUNS", font=_get_font("sans_bold", 12), fill=TEXT_MUTED)
        row_y = feed_y + 22
        f_rnum = _get_font("mono_bold", 15)
        f_rtitle = _get_font("sans", 15)
        f_rst = _get_font("sans_bold", 12)
        if snap.recent_runs:
            for recent_run in snap.recent_runs[:5]:
                self._draw_recent_run_row(
                    draw,
                    recent_run,
                    x=rail_x,
                    y=row_y,
                    w=rail_w,
                    f_num=f_rnum,
                    f_title=f_rtitle,
                    f_st=f_rst,
                )
                row_y += 38
        else:
            draw.text((rail_x, row_y + 10), "No completed runs recorded yet.", font=f_rtitle, fill=TEXT_MUTED)

    # ------------------------------------------------------------------
    # View 3: Queue & Delivery Analytics Spotlight
    # ------------------------------------------------------------------

    def _draw_queue_spotlight_body(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        w: int,
        h: int,
    ) -> None:
        top = 68
        body_h = h - top - 14  # 380px

        # Top row: 5 full-width Queue Stage Tiles
        stage_h = 104
        gap = 14
        tile_w = (w - 32 - gap * 4) // 5
        stages = [
            ("READY QUEUE", snap.ready_count, "eligible & rework", SKY),
            ("IN PROGRESS", snap.in_progress_count, f"{len(snap.active_runs)}/{snap.max_parallel} workers", CYAN),
            ("READY FOR MERGE", snap.review_count, f"{snap.open_pr_count} open PRs", VIOLET),
            ("BLOCKED / HUMAN", snap.blocked_count, "needs attention" if snap.blocked_count else "all clear", ROSE if snap.blocked_count else EMERALD),
            ("DELIVERED (30D)", snap.delivered_count, f"{snap.success_rate_pct:.0f}% success rate", EMERALD),
        ]
        f_slbl = _get_font("sans_bold", 13)
        f_sval = _get_font("mono_bold", 42)
        f_ssub = _get_font("sans", 14)
        for i, (lbl, count, sub, col) in enumerate(stages):
            tx = 16 + i * (tile_w + gap)
            _draw_card(draw, tx, top, tile_w, stage_h, accent=col)
            draw.text((tx + 18, top + 12), lbl, font=f_slbl, fill=TEXT_SECONDARY)
            draw.text((tx + 18, top + 34), str(count), font=f_sval, fill=col)
            sw = _text_width(draw, sub, f_ssub)
            draw.text((tx + tile_w - 18 - sw, top + 64), sub, font=f_ssub, fill=TEXT_SECONDARY)

        # Bottom split: Left = 30d Economics & Throughput, Right = Expanded Recent Runs Table
        bot_y = top + stage_h + 14
        bot_h = body_h - stage_h - 14
        left_w = 640
        _draw_card(draw, 16, bot_y, left_w, bot_h, accent=EMERALD)
        draw.text((34, bot_y + 14), "30-DAY FACTORY ECONOMICS & SPEED", font=_get_font("sans_bold", 14), fill=TEXT_SECONDARY)
        draw.line((32, bot_y + 40, 16 + left_w - 16, bot_y + 40), fill=BORDER_COLOR, width=1)

        econ_gap = 12
        ew = (left_w - 36 - econ_gap) // 2
        eh = (bot_h - 68 - econ_gap) // 2
        econ_cards = [
            ("AVG THROUGHPUT", f"{snap.avg_tps:.1f} tok/s" if snap.avg_tps > 0 else "--", "local LLM velocity", CYAN),
            ("LOCAL COMPUTE SHARE", f"{snap.local_share_pct:.1f}%", "zero-API-cost tokens", SKY),
            ("ACTUAL SPEND (30D)", f"${snap.actual_cost_usd:.2f}", "recorded API spend", TEXT_PRIMARY),
            ("EST. NET SAVINGS", f"${snap.net_savings_usd:.2f}", "vs frontier-only", EMERALD),
        ]
        for idx, (lbl, val, sub, col) in enumerate(econ_cards):
            row, col_i = divmod(idx, 2)
            ex = 34 + col_i * (ew + econ_gap)
            ey = bot_y + 52 + row * (eh + econ_gap)
            draw.rounded_rectangle(
                (ex, ey, ex + ew, ey + eh),
                radius=9,
                fill=CARD_INNER_BG,
                outline=BORDER_COLOR,
                width=1,
            )
            draw.text((ex + 14, ey + 10), lbl, font=_get_font("sans_bold", 12), fill=TEXT_MUTED)
            draw.text((ex + 14, ey + 32), val, font=_get_font("mono_bold", 26), fill=col)
            draw.text((ex + 14, ey + eh - 24), sub, font=_get_font("sans", 13), fill=TEXT_SECONDARY)

        # Right: Expanded Recent Runs Table
        rx = 16 + left_w + 16
        rw = w - rx - 16
        _draw_card(draw, rx, bot_y, rw, bot_h, accent=VIOLET)
        draw.text((rx + 18, bot_y + 14), "RECENT FACTORY RUNS", font=_get_font("sans_bold", 14), fill=TEXT_SECONDARY)
        draw.line((rx + 16, bot_y + 40, rx + rw - 16, bot_y + 40), fill=BORDER_COLOR, width=1)

        row_y = bot_y + 52
        f_num = _get_font("mono_bold", 16)
        f_title = _get_font("sans", 16)
        f_meta = _get_font("mono", 14)
        f_st = _get_font("sans_bold", 12)
        if not snap.recent_runs:
            draw.text((rx + 18, row_y + 16), "No completed runs recorded yet.", font=f_title, fill=TEXT_MUTED)
            return

        for run in snap.recent_runs[:5]:
            st_lbl, st_fg, st_bg = _status_style(run.final_status)
            draw.rounded_rectangle(
                (rx + 16, row_y, rx + rw - 16, row_y + 34),
                radius=7,
                fill=CARD_INNER_BG,
            )
            draw.ellipse((rx + 28, row_y + 13, rx + 36, row_y + 21), fill=st_fg)
            num_txt = f"#{run.issue_number}"
            draw.text((rx + 46, row_y + 7), num_txt, font=f_num, fill=CYAN)

            st_w = _text_width(draw, st_lbl, f_st) + 20
            _draw_pill(
                draw,
                rx + rw - 24 - st_w,
                row_y + 5,
                st_lbl,
                fg=st_fg,
                bg=st_bg,
                font=f_st,
                pad_x=10,
                height=24,
            )

            meta_txt = (
                f"{('PR #' + str(run.pr_number)) if run.pr_number else 'no PR':<8}  "
                f"{_format_tokens(run.total_tokens):>6} tok  "
                f"{run.avg_tps:4.1f} t/s"
            )
            mw = _text_width(draw, meta_txt, f_meta)
            meta_x = rx + rw - 38 - st_w - mw
            draw.text((meta_x, row_y + 8), meta_txt, font=f_meta, fill=TEXT_SECONDARY)

            title_max_w = max(120, meta_x - (rx + 120))
            title = _truncate_text(draw, run.issue_title or run.run_id, f_title, title_max_w)
            draw.text((rx + 112, row_y + 7), title, font=f_title, fill=TEXT_PRIMARY)
            row_y += 40

    # ------------------------------------------------------------------
    # View 4: Master Server Thermals & Compute Spotlight
    # ------------------------------------------------------------------

    def _draw_thermals_spotlight_body(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        w: int,
        h: int,
    ) -> None:
        top = 68
        body_h = h - top - 14  # 380px
        gap = 16

        # Left column (620px): Master CPU Telemetry + large sparkline
        cpu_w = 610
        _draw_card(draw, 16, top, cpu_w, body_h, accent=_temp_color(snap.cpu_temp_c))
        draw.text((34, top + 14), "CPU THERMALS & LOAD", font=_get_font("sans_bold", 15), fill=SKY)
        load_txt = (
            f"LOAD {snap.cpu_load_avg[0]:.2f} / {snap.cpu_load_avg[1]:.2f} / {snap.cpu_load_avg[2]:.2f}"
            if len(snap.cpu_load_avg) >= 3
            else (f"LOAD {snap.cpu_load_avg[0]:.2f}" if snap.cpu_load_avg else "")
        )
        if load_txt:
            lw = _text_width(draw, load_txt, _get_font("mono_bold", 14))
            draw.text((16 + cpu_w - 18 - lw, top + 15), load_txt, font=_get_font("mono_bold", 14), fill=TEXT_SECONDARY)
        draw.line((32, top + 42, 16 + cpu_w - 16, top + 42), fill=BORDER_COLOR, width=1)

        cpu_t = f"{snap.cpu_temp_c:.0f}°C" if snap.cpu_temp_c is not None else "--°C"
        draw.text((34, top + 56), cpu_t, font=_get_font("mono_bold", 64), fill=_temp_color(snap.cpu_temp_c))

        cpu_u = f"{snap.cpu_usage_percent:.0f}%" if snap.cpu_usage_percent is not None else "--%"
        draw.text((290, top + 66), cpu_u, font=_get_font("mono_bold", 48), fill=TEXT_PRIMARY)

        sub_parts = []
        if snap.cpu_cores:
            sub_parts.append(f"{snap.cpu_cores} threads")
        if snap.cpu_freq_mhz:
            sub_parts.append(f"{snap.cpu_freq_mhz / 1000.0:.2f} GHz")
        if sub_parts:
            draw.text((290, top + 124), "  ·  ".join(sub_parts), font=_get_font("sans", 16), fill=TEXT_SECONDARY)

        _draw_progress_bar(
            draw, 34, top + 162, cpu_w - 36, 14, snap.cpu_usage_percent, fill_color=_usage_color(snap.cpu_usage_percent)
        )
        _draw_sparkline(
            draw, 34, top + 194, cpu_w - 36, body_h - 212, snap.cpu_history, color=SKY
        )
        draw.text((46, top + 202), "CPU UTILIZATION HISTORY", font=_get_font("sans_bold", 12), fill=TEXT_MUTED)

        # Center column (760px): Master GPU Telemetry + VRAM + large sparkline
        gpu_x = 16 + cpu_w + gap
        gpu_w = 760
        gpu = snap.gpus[0] if snap.gpus else None
        _draw_card(
            draw,
            gpu_x,
            top,
            gpu_w,
            body_h,
            accent=_temp_color(gpu.temperature_c if gpu else None),
        )
        g_header = f"GPU · {_compact_gpu_name(gpu.name)}" if gpu else "GPU COMPUTE"
        draw.text(
            (gpu_x + 18, top + 14),
            _truncate_text(draw, g_header.upper(), _get_font("sans_bold", 15), gpu_w - 220),
            font=_get_font("sans_bold", 15),
            fill=EMERALD,
        )
        if gpu and gpu.clock_mhz is not None:
            clk = f"{gpu.clock_mhz:.0f} MHz"
            cw = _text_width(draw, clk, _get_font("mono_bold", 14))
            draw.text((gpu_x + gpu_w - 18 - cw, top + 15), clk, font=_get_font("mono_bold", 14), fill=TEXT_SECONDARY)
        draw.line((gpu_x + 16, top + 42, gpu_x + gpu_w - 16, top + 42), fill=BORDER_COLOR, width=1)

        if gpu is not None:
            gt = f"{gpu.temperature_c:.0f}°C" if gpu.temperature_c is not None else "--°C"
            draw.text((gpu_x + 18, top + 56), gt, font=_get_font("mono_bold", 64), fill=_temp_color(gpu.temperature_c))
            gu = f"{gpu.utilization_percent:.0f}%" if gpu.utilization_percent is not None else "--%"
            draw.text((gpu_x + 270, top + 66), gu, font=_get_font("mono_bold", 48), fill=TEXT_PRIMARY)

            pf: list[str] = []
            if gpu.power_draw_w is not None:
                pf.append(
                    f"{gpu.power_draw_w:.0f}/{gpu.power_limit_w:.0f}W"
                    if gpu.power_limit_w
                    else f"{gpu.power_draw_w:.0f}W"
                )
            if gpu.fan_speed_percent is not None:
                pf.append(f"FAN {gpu.fan_speed_percent:.0f}%")
            if pf:
                draw.text((gpu_x + 270, top + 124), "  ·  ".join(pf), font=_get_font("mono", 16), fill=TEXT_SECONDARY)

            # Dedicated wide VRAM bar
            vram_pct = gpu.vram_percent
            vram_lbl = (
                f"VRAM  {_format_mb_gb(gpu.memory_used_mb)} / {_format_mb_gb(gpu.memory_total_mb)}"
                + (f"  ({vram_pct:.0f}%)" if vram_pct is not None else "")
                if gpu.memory_total_mb
                else "VRAM --"
            )
            draw.text((gpu_x + 18, top + 158), vram_lbl, font=_get_font("mono_bold", 15), fill=VIOLET)
            _draw_progress_bar(draw, gpu_x + 18, top + 182, gpu_w - 36, 14, vram_pct, fill_color=VIOLET)

            _draw_sparkline(
                draw, gpu_x + 18, top + 212, gpu_w - 36, body_h - 230, gpu.history, color=EMERALD
            )
            draw.text((gpu_x + 30, top + 220), "GPU UTILIZATION HISTORY", font=_get_font("sans_bold", 12), fill=TEXT_MUTED)
        else:
            draw.text((gpu_x + 18, top + 84), "NO DISCRETE GPU DETECTED", font=_get_font("sans_bold", 26), fill=TEXT_MUTED)
            _draw_sparkline(
                draw, gpu_x + 18, top + 150, gpu_w - 36, body_h - 168, snap.mem_history, color=VIOLET
            )

        # Right column (remaining ~490px): RAM, Disk, and Live Inference Status
        rx = gpu_x + gpu_w + gap
        rw = w - rx - 16
        _draw_card(draw, rx, top, rw, body_h, accent=CYAN)
        draw.text((rx + 18, top + 14), "MEMORY & STORAGE", font=_get_font("sans_bold", 15), fill=CYAN)
        draw.line((rx + 16, top + 42, rx + rw - 16, top + 42), fill=BORDER_COLOR, width=1)

        # RAM card
        ry = top + 56
        draw.text((rx + 18, ry), "SYSTEM RAM", font=_get_font("sans_bold", 13), fill=TEXT_MUTED)
        ram_pct_s = f"{snap.mem_usage_percent:.0f}%" if snap.mem_usage_percent is not None else "--%"
        draw.text((rx + 18, ry + 22), ram_pct_s, font=_get_font("mono_bold", 40), fill=CYAN)
        ram_gb = (
            f"{_format_bytes_gb(snap.mem_used_bytes)} / {_format_bytes_gb(snap.mem_total_bytes)}"
            if snap.mem_total_bytes
            else ""
        )
        if ram_gb:
            draw.text((rx + 145, ry + 36), ram_gb, font=_get_font("mono_bold", 18), fill=TEXT_PRIMARY)
        _draw_progress_bar(draw, rx + 18, ry + 76, rw - 36, 12, snap.mem_usage_percent, fill_color=CYAN)

        # Disk card
        dy = ry + 110
        draw.text((rx + 18, dy), "WORKSPACE DISK", font=_get_font("sans_bold", 13), fill=TEXT_MUTED)
        disk_pct_s = f"{snap.disk_usage_percent:.0f}%" if snap.disk_usage_percent is not None else "--%"
        draw.text((rx + 18, dy + 22), disk_pct_s, font=_get_font("mono_bold", 40), fill=_usage_color(snap.disk_usage_percent))
        _draw_progress_bar(
            draw, rx + 18, dy + 76, rw - 36, 12, snap.disk_usage_percent, fill_color=_usage_color(snap.disk_usage_percent)
        )

        # Bottom live inference badge
        fy = top + body_h - 84
        draw.rounded_rectangle(
            (rx + 16, fy, rx + rw - 16, top + body_h - 16),
            radius=9,
            fill=CARD_INNER_BG,
            outline=BORDER_COLOR,
            width=1,
        )
        if snap.active_runs:
            r0 = snap.active_runs[0]
            tps = r0.current_tps or r0.avg_tps
            draw.text((rx + 30, fy + 10), f"RUNNING #{r0.issue_number} · {r0.current_phase.upper()}", font=_get_font("sans_bold", 13), fill=EMERALD)
            draw.text((rx + 30, fy + 34), f"{tps:.1f} tok/s  ·  {r0.active_model or r0.active_tier}", font=_get_font("mono_bold", 16), fill=TEXT_PRIMARY)
        else:
            draw.text((rx + 30, fy + 10), "FACTORY STATUS", font=_get_font("sans_bold", 13), fill=TEXT_MUTED)
            draw.text((rx + 30, fy + 34), f"{snap.worker_state.upper()}  ·  {snap.ready_count} ready", font=_get_font("mono_bold", 16), fill=SKY)

    # ------------------------------------------------------------------
    # Shared Cockpit Sub-Panels
    # ------------------------------------------------------------------

    def _draw_pipeline_zone(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        accent = EMERALD if snap.active_runs else (AMBER if snap.paused else BORDER_BRIGHT)
        _draw_card(draw, x, y, w, h, accent=accent)

        f_sec = _get_font("sans_bold", 14)
        f_sub = _get_font("mono_bold", 14)
        draw.text((x + 18, y + 14), "ACTIVE PIPELINE", font=f_sec, fill=TEXT_SECONDARY)

        slot_txt = f"{len(snap.active_runs)}/{snap.max_parallel} WORKERS"
        slot_w = _text_width(draw, slot_txt, f_sub)
        draw.text(
            (x + w - 18 - slot_w, y + 14),
            slot_txt,
            font=f_sub,
            fill=CYAN if snap.active_runs else TEXT_MUTED,
        )
        draw.line((x + 16, y + 40, x + w - 16, y + 40), fill=BORDER_COLOR, width=1)

        if not snap.active_runs:
            self._draw_idle_pipeline(draw, snap, x=x + 16, y=y + 52, w=w - 32, h=h - 66)
        elif len(snap.active_runs) == 1:
            self._draw_single_active_run(
                draw, snap.active_runs[0], x=x + 16, y=y + 52, w=w - 32, h=h - 66
            )
        else:
            self._draw_parallel_active_runs(
                draw, snap.active_runs, x=x + 16, y=y + 52, w=w - 32, h=h - 66
            )

    def _draw_single_active_run(
        self,
        draw: ImageDraw.ImageDraw,
        run: HudActiveRun,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        f_num = _get_font("mono_bold", 26)
        f_title = _get_font("sans_bold", 21)
        f_action = _get_font("sans", 16)
        f_pill = _get_font("sans_bold", 13)

        num_txt = f"#{run.issue_number}"
        draw.text((x, y), num_txt, font=f_num, fill=CYAN)
        num_w = _text_width(draw, num_txt, f_num)

        title = _truncate_text(draw, run.issue_title or "Untitled issue", f_title, w - num_w - 14)
        draw.text((x + num_w + 12, y + 3), title, font=f_title, fill=TEXT_PRIMARY)

        action = _truncate_text(
            draw,
            run.current_action or f"Executing phase: {run.current_phase}",
            f_action,
            w,
        )
        draw.text((x, y + 38), action, font=f_action, fill=TEXT_SECONDARY)

        py = y + 70
        px = x
        tier_fg = VIOLET if run.active_tier == "frontier" else EMERALD
        tier_bg = VIOLET_DIM if run.active_tier == "frontier" else EMERALD_DIM
        model_label = run.active_model or run.active_tier.upper()
        model_label = _truncate_text(draw, f"{run.active_tier.upper()} · {model_label}", f_pill, 340)
        px += _draw_pill(draw, px, py, model_label, fg=tier_fg, bg=tier_bg, font=f_pill, height=26) + 10

        if run.rework_cycles > 0:
            rw_lbl = f"REWORK {run.rework_cycles}/{max(1, run.max_rework_cycles)}"
            px += _draw_pill(draw, px, py, rw_lbl, fg=AMBER, bg=AMBER_DIM, font=f_pill, height=26) + 10

        if run.streaming_state == "generating":
            _draw_pill(
                draw, px, py, "STREAMING", fg=CYAN, bg=CYAN_DIM, font=f_pill, height=26, dot=True
            )

        self._draw_phase_stepper(draw, run, x=x, y=y + 114, w=w)

        box_y = y + h - 102
        box_h = 96
        gap = 10
        box_w = (w - gap * 3) // 4
        tps = run.current_tps if run.current_tps > 0 else run.avg_tps
        step_str = (
            f"{run.current_step}/{run.max_steps}" if run.max_steps > 0 else str(run.current_step)
        )
        metrics = [
            ("STEP", step_str, SKY),
            ("SPEED", f"{tps:.1f}" if tps > 0 else "--", CYAN),
            ("TOKENS", _format_tokens(run.total_tokens), TEXT_PRIMARY),
            ("ELAPSED", _format_elapsed(run.started_at), EMERALD),
        ]
        f_lbl = _get_font("sans_bold", 12)
        f_val = _get_font("mono_bold", 24)
        f_unit = _get_font("sans", 12)
        for i, (lbl, val, col) in enumerate(metrics):
            bx = x + i * (box_w + gap)
            draw.rounded_rectangle(
                (bx, box_y, bx + box_w, box_y + box_h),
                radius=8,
                fill=CARD_INNER_BG,
                outline=BORDER_COLOR,
                width=1,
            )
            draw.text((bx + 12, box_y + 10), lbl, font=f_lbl, fill=TEXT_MUTED)
            draw.text((bx + 12, box_y + 34), val, font=f_val, fill=col)
            if lbl == "SPEED" and tps > 0:
                draw.text((bx + 12, box_y + 68), "tok/s", font=f_unit, fill=TEXT_SECONDARY)
            elif lbl == "TOKENS" and run.estimated_cost_usd > 0:
                draw.text(
                    (bx + 12, box_y + 68),
                    f"${run.estimated_cost_usd:.3f}",
                    font=f_unit,
                    fill=TEXT_SECONDARY,
                )
            elif lbl == "STEP":
                draw.text(
                    (bx + 12, box_y + 68),
                    run.current_phase.upper()[:12],
                    font=f_unit,
                    fill=TEXT_SECONDARY,
                )

    def _draw_phase_stepper(
        self,
        draw: ImageDraw.ImageDraw,
        run: HudActiveRun,
        *,
        x: int,
        y: int,
        w: int,
        pill_h: int = 54,
    ) -> None:
        active_idx = _PHASE_ALIASES.get(run.current_phase.lower(), 0)
        completed_set = {_PHASE_ALIASES.get(p, -1) for p in run.completed_phases}
        n = len(_PIPELINE_PHASES)
        gap = 6
        pill_w = (w - gap * (n - 1)) // n
        f_idx = _get_font("mono_bold", 13 if pill_h >= 60 else 12)
        f_lbl = _get_font("sans_bold", 14 if pill_h >= 60 else 12)

        for i, (_, label) in enumerate(_PIPELINE_PHASES):
            px = x + i * (pill_w + gap)
            is_active = i == active_idx
            is_done = (i < active_idx) or (i in completed_set and not is_active)

            if is_active:
                bg, border, fg = CYAN_DIM, CYAN, TEXT_PRIMARY
            elif is_done:
                bg, border, fg = EMERALD_DIM, EMERALD, EMERALD
            else:
                bg, border, fg = CARD_INNER_BG, BORDER_COLOR, TEXT_MUTED

            draw.rounded_rectangle(
                (px, y, px + pill_w, y + pill_h),
                radius=8,
                fill=bg,
                outline=border,
                width=2 if is_active else 1,
            )
            cx = px + pill_w // 2
            top_cy = y + (18 if pill_h >= 60 else 15)
            if is_done:
                _draw_checkmark(draw, cx, top_cy, color=EMERALD, size=6)
            elif is_active:
                draw.ellipse((cx - 5, top_cy - 5, cx + 5, top_cy + 5), fill=CYAN)
            else:
                marker = str(i + 1)
                mw = _text_width(draw, marker, f_idx)
                draw.text((cx - mw // 2, top_cy - 7), marker, font=f_idx, fill=fg)

            lw = _text_width(draw, label, f_lbl)
            draw.text((cx - lw // 2, y + pill_h - 24), label, font=f_lbl, fill=fg)

    def _draw_parallel_active_runs(
        self,
        draw: ImageDraw.ImageDraw,
        runs: tuple[HudActiveRun, ...],
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        visible = runs[:3]
        gap = 10
        row_h = min(98, (h - gap * (len(visible) - 1)) // len(visible))
        f_num = _get_font("mono_bold", 20)
        f_title = _get_font("sans_bold", 17)
        f_meta = _get_font("mono", 14)
        f_pill = _get_font("sans_bold", 12)

        for idx, run in enumerate(visible):
            ry = y + idx * (row_h + gap)
            draw.rounded_rectangle(
                (x, ry, x + w, ry + row_h),
                radius=9,
                fill=CARD_INNER_BG,
                outline=CYAN if idx == 0 else BORDER_COLOR,
                width=1,
            )
            num_txt = f"#{run.issue_number}"
            draw.text((x + 12, ry + 10), num_txt, font=f_num, fill=CYAN)
            nw = _text_width(draw, num_txt, f_num)

            phase_txt = run.current_phase.upper()[:10]
            pw = _text_width(draw, phase_txt, f_pill) + 20
            _draw_pill(
                draw,
                x + w - 12 - pw,
                ry + 10,
                phase_txt,
                fg=CYAN,
                bg=CYAN_DIM,
                font=f_pill,
                pad_x=10,
                height=24,
            )

            title = _truncate_text(
                draw, run.issue_title or "Untitled issue", f_title, w - nw - pw - 42
            )
            draw.text((x + 20 + nw, ry + 12), title, font=f_title, fill=TEXT_PRIMARY)

            phase_idx = _PHASE_ALIASES.get(run.current_phase.lower(), 0)
            pct = ((phase_idx + 1) / len(_PIPELINE_PHASES)) * 100.0
            _draw_progress_bar(draw, x + 12, ry + 48, w - 24, 8, pct, fill_color=CYAN)

            tps = run.current_tps if run.current_tps > 0 else run.avg_tps
            meta = (
                f"Step {run.current_step}/{run.max_steps or '?'}   "
                f"{tps:.1f} tok/s   {_format_tokens(run.total_tokens)} tok   "
                f"{_format_elapsed(run.started_at)}"
            )
            draw.text((x + 12, ry + 66), meta, font=f_meta, fill=TEXT_SECONDARY)

    def _draw_idle_pipeline(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        f_big = _get_font("sans_bold", 24)
        f_sub = _get_font("sans", 16)
        f_lbl = _get_font("sans_bold", 13)
        f_mono = _get_font("mono_bold", 17)

        if not snap.factory_online:
            headline, color, detail = (
                "FACTORY CONTROL PLANE OFFLINE",
                ROSE,
                "Showing local server thermals · waiting for vibefab ui",
            )
        elif snap.paused:
            headline, color, detail = (
                "FACTORY PAUSED",
                AMBER,
                snap.pause_reason or "Paused by operator — resume in VibeFab UI",
            )
        else:
            headline, color, detail = (
                "FACTORY IDLE — STANDBY",
                SKY,
                f"{snap.ready_count} ready issues in queue · "
                + ("daemon watching" if snap.daemon_running else "manual trigger mode"),
            )

        draw.rounded_rectangle(
            (x, y, x + w, y + 112),
            radius=10,
            fill=CARD_INNER_BG,
            outline=BORDER_COLOR,
            width=1,
        )
        draw.text((x + 18, y + 20), headline, font=f_big, fill=color)
        draw.text(
            (x + 18, y + 60),
            _truncate_text(draw, detail, f_sub, w - 36),
            font=f_sub,
            fill=TEXT_SECONDARY,
        )

        if snap.recent_runs:
            last = snap.recent_runs[0]
            ly = y + 130
            lh = h - 134
            draw.rounded_rectangle(
                (x, ly, x + w, ly + lh),
                radius=10,
                fill=CARD_INNER_BG,
                outline=BORDER_COLOR,
                width=1,
            )
            draw.text((x + 18, ly + 14), "LAST COMPLETED RUN", font=f_lbl, fill=TEXT_MUTED)
            st_lbl, st_fg, st_bg = _status_style(last.final_status)
            st_w = _text_width(draw, st_lbl, f_lbl) + 24
            _draw_pill(
                draw, x + w - 16 - st_w, ly + 10, st_lbl, fg=st_fg, bg=st_bg, font=f_lbl, height=24
            )

            title = _truncate_text(
                draw,
                f"#{last.issue_number}  {last.issue_title or 'Run ' + last.run_id}",
                _get_font("sans_bold", 19),
                w - 36,
            )
            draw.text((x + 18, ly + 46), title, font=_get_font("sans_bold", 19), fill=TEXT_PRIMARY)

            pr_str = f"PR #{last.pr_number}" if last.pr_number else "No PR"
            stats = (
                f"{pr_str}   ·   {_format_tokens(last.total_tokens)} tok   ·   "
                f"{last.avg_tps:.1f} tok/s   ·   ${last.estimated_cost_usd:.3f}"
            )
            draw.text((x + 18, ly + 84), stats, font=f_mono, fill=TEXT_SECONDARY)

    def _draw_queue_zone(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        accent = ROSE if snap.blocked_count > 0 else CYAN
        _draw_card(draw, x, y, w, h, accent=accent)

        f_sec = _get_font("sans_bold", 14)
        f_sub = _get_font("mono_bold", 14)
        draw.text((x + 18, y + 14), "QUEUE & THROUGHPUT", font=f_sec, fill=TEXT_SECONDARY)

        pr_txt = f"{snap.open_pr_count} OPEN PRs"
        pr_w = _text_width(draw, pr_txt, f_sub)
        draw.text((x + w - 18 - pr_w, y + 14), pr_txt, font=f_sub, fill=VIOLET)
        draw.line((x + 16, y + 40, x + w - 16, y + 40), fill=BORDER_COLOR, width=1)

        ix = x + 16
        iw = w - 32
        tile_y = y + 52
        tile_h = 84
        gap = 10
        tile_w = (iw - gap * 3) // 4
        buckets = [
            ("READY", snap.ready_count, SKY),
            ("ACTIVE", snap.in_progress_count, CYAN),
            ("REVIEW", snap.review_count, VIOLET),
            ("BLOCKED", snap.blocked_count, ROSE if snap.blocked_count > 0 else TEXT_MUTED),
        ]
        f_blbl = _get_font("sans_bold", 12)
        f_bval = _get_font("mono_bold", 34)
        for i, (lbl, count, col) in enumerate(buckets):
            bx = ix + i * (tile_w + gap)
            outline = ROSE if (lbl == "BLOCKED" and count > 0) else BORDER_COLOR
            draw.rounded_rectangle(
                (bx, tile_y, bx + tile_w, tile_y + tile_h),
                radius=9,
                fill=CARD_INNER_BG,
                outline=outline,
                width=2 if outline == ROSE else 1,
            )
            draw.rounded_rectangle((bx + 10, tile_y, bx + tile_w - 10, tile_y + 3), radius=1, fill=col)
            draw.text((bx + 12, tile_y + 10), lbl, font=f_blbl, fill=TEXT_SECONDARY)
            draw.text((bx + 12, tile_y + 32), str(count), font=f_bval, fill=col)

        kpi_y = tile_y + tile_h + 12
        kpi_h = 86
        kpi_w = (iw - gap * 2) // 3
        kpis = [
            (
                "DELIVERED (30D)",
                str(snap.delivered_count),
                f"{snap.success_rate_pct:.0f}% success",
                EMERALD,
            ),
            (
                "AVG SPEED",
                f"{snap.avg_tps:.1f}" if snap.avg_tps > 0 else "--",
                f"tok/s · {snap.local_share_pct:.0f}% local",
                CYAN,
            ),
            (
                "COST / SAVED",
                f"${snap.actual_cost_usd:.2f}",
                f"saved ${snap.net_savings_usd:.2f}" if snap.net_savings_usd > 0 else "local compute",
                EMERALD if snap.net_savings_usd > 0 else SKY,
            ),
        ]
        f_kval = _get_font("mono_bold", 24)
        f_ksub = _get_font("sans", 12)
        for i, (lbl, val, sub, col) in enumerate(kpis):
            kx = ix + i * (kpi_w + gap)
            draw.rounded_rectangle(
                (kx, kpi_y, kx + kpi_w, kpi_y + kpi_h),
                radius=9,
                fill=CARD_INNER_BG,
                outline=BORDER_COLOR,
                width=1,
            )
            draw.text((kx + 12, kpi_y + 10), lbl, font=f_blbl, fill=TEXT_MUTED)
            draw.text((kx + 12, kpi_y + 32), val, font=f_kval, fill=col)
            draw.text(
                (kx + 12, kpi_y + 64),
                _truncate_text(draw, sub, f_ksub, kpi_w - 20),
                font=f_ksub,
                fill=TEXT_SECONDARY,
            )

        feed_y = kpi_y + kpi_h + 14
        draw.text((ix, feed_y), "RECENT RUNS", font=f_blbl, fill=TEXT_MUTED)
        row_y = feed_y + 20
        f_rnum = _get_font("mono_bold", 15)
        f_rtitle = _get_font("sans", 15)
        f_rst = _get_font("sans_bold", 12)

        if not snap.recent_runs:
            draw.text((ix, row_y + 12), "No completed runs recorded yet.", font=f_rtitle, fill=TEXT_MUTED)
            return

        for run in snap.recent_runs[:3]:
            self._draw_recent_run_row(
                draw, run, x=ix, y=row_y, w=iw, f_num=f_rnum, f_title=f_rtitle, f_st=f_rst
            )
            row_y += 34

    def _draw_recent_run_row(
        self,
        draw: ImageDraw.ImageDraw,
        run: HudRecentRun,
        *,
        x: int,
        y: int,
        w: int,
        f_num: ImageFont.FreeTypeFont | ImageFont.ImageFont,
        f_title: ImageFont.FreeTypeFont | ImageFont.ImageFont,
        f_st: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    ) -> None:
        st_lbl, st_fg, st_bg = _status_style(run.final_status)
        draw.rounded_rectangle((x, y, x + w, y + 28), radius=6, fill=CARD_INNER_BG)
        draw.ellipse((x + 10, y + 10, x + 18, y + 18), fill=st_fg)

        num_txt = f"#{run.issue_number}"
        draw.text((x + 26, y + 5), num_txt, font=f_num, fill=TEXT_PRIMARY)
        nw = _text_width(draw, num_txt, f_num)

        st_w = _text_width(draw, st_lbl, f_st) + 18
        _draw_pill(
            draw,
            x + w - st_w - 4,
            y + 3,
            st_lbl,
            fg=st_fg,
            bg=st_bg,
            font=f_st,
            pad_x=9,
            height=22,
        )

        title = _truncate_text(
            draw, run.issue_title or run.run_id, f_title, w - nw - st_w - 46
        )
        draw.text((x + 34 + nw, y + 5), title, font=f_title, fill=TEXT_SECONDARY)

    def _draw_hardware_zone(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        max_temp = max(
            [t for t in [snap.cpu_temp_c, *(g.temperature_c for g in snap.gpus)] if t is not None],
            default=None,
        )
        _draw_card(draw, x, y, w, h, accent=_temp_color(max_temp))

        f_sec = _get_font("sans_bold", 14)
        f_sub = _get_font("mono_bold", 14)
        draw.text((x + 18, y + 14), "SERVER THERMALS & COMPUTE", font=f_sec, fill=TEXT_SECONDARY)

        load_txt = f"LOAD {snap.cpu_load_avg[0]:.2f}" if snap.cpu_load_avg else ""
        if load_txt:
            lw = _text_width(draw, load_txt, f_sub)
            draw.text((x + w - 18 - lw, y + 14), load_txt, font=f_sub, fill=TEXT_SECONDARY)
        draw.line((x + 16, y + 40, x + w - 16, y + 40), fill=BORDER_COLOR, width=1)

        ix = x + 16
        iw = w - 32

        cpu_y = y + 50
        cpu_h = 108
        self._draw_cpu_card(draw, snap, x=ix, y=cpu_y, w=iw, h=cpu_h)

        gpu_y = cpu_y + cpu_h + 10
        gpu_h = 136
        if snap.gpus:
            self._draw_gpu_section(draw, snap.gpus, x=ix, y=gpu_y, w=iw, h=gpu_h)
        else:
            self._draw_no_gpu_card(draw, snap, x=ix, y=gpu_y, w=iw, h=gpu_h)

        mem_y = gpu_y + gpu_h + 10
        mem_h = h - (mem_y - y) - 12
        self._draw_mem_disk_strip(draw, snap, x=ix, y=mem_y, w=iw, h=max(52, mem_h))

    def _draw_cpu_card(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        draw.rounded_rectangle(
            (x, y, x + w, y + h), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1
        )
        f_lbl = _get_font("sans_bold", 13)
        f_temp = _get_font("mono_bold", 34)
        f_pct = _get_font("mono_bold", 26)
        f_meta = _get_font("sans", 13)

        cores_str = f"{snap.cpu_cores}T" if snap.cpu_cores else ""
        freq_str = f"{snap.cpu_freq_mhz / 1000.0:.2f} GHz" if snap.cpu_freq_mhz else ""
        header = " · ".join(p for p in ("CPU", cores_str, freq_str) if p)
        draw.text((x + 14, y + 10), header, font=f_lbl, fill=SKY)

        temp_str = f"{snap.cpu_temp_c:.0f}°C" if snap.cpu_temp_c is not None else "--°C"
        draw.text((x + 14, y + 34), temp_str, font=f_temp, fill=_temp_color(snap.cpu_temp_c))

        pct_str = f"{snap.cpu_usage_percent:.0f}%" if snap.cpu_usage_percent is not None else "--%"
        draw.text((x + 148, y + 40), pct_str, font=f_pct, fill=TEXT_PRIMARY)

        _draw_progress_bar(
            draw,
            x + 14,
            y + h - 18,
            w - 220,
            8,
            snap.cpu_usage_percent,
            fill_color=_usage_color(snap.cpu_usage_percent),
        )

        sp_w = 186
        sp_h = h - 22
        _draw_sparkline(
            draw,
            x + w - sp_w - 12,
            y + 11,
            sp_w,
            sp_h,
            snap.cpu_history,
            color=SKY,
        )
        draw.text((x + w - sp_w - 4, y + 16), "LOAD %", font=f_meta, fill=TEXT_MUTED)

    def _draw_gpu_section(
        self,
        draw: ImageDraw.ImageDraw,
        gpus: tuple[HudGpuStats, ...],
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        if len(gpus) == 1:
            self._draw_single_gpu_card(draw, gpus[0], x=x, y=y, w=w, h=h)
            return
        gap = 10
        half_w = (w - gap) // 2
        for i, gpu in enumerate(gpus[:2]):
            self._draw_compact_gpu_card(draw, gpu, x=x + i * (half_w + gap), y=y, w=half_w, h=h)

    def _draw_single_gpu_card(
        self,
        draw: ImageDraw.ImageDraw,
        gpu: HudGpuStats,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        draw.rounded_rectangle(
            (x, y, x + w, y + h), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1
        )
        f_lbl = _get_font("sans_bold", 13)
        f_temp = _get_font("mono_bold", 34)
        f_pct = _get_font("mono_bold", 26)
        f_meta = _get_font("mono", 13)

        name = _truncate_text(draw, f"GPU · {_compact_gpu_name(gpu.name)}", f_lbl, w - 210)
        draw.text((x + 14, y + 10), name, font=f_lbl, fill=EMERALD)

        pf_parts: list[str] = []
        if gpu.power_draw_w is not None:
            if gpu.power_limit_w is not None:
                pf_parts.append(f"{gpu.power_draw_w:.0f}/{gpu.power_limit_w:.0f}W")
            else:
                pf_parts.append(f"{gpu.power_draw_w:.0f}W")
        if gpu.fan_speed_percent is not None:
            pf_parts.append(f"FAN {gpu.fan_speed_percent:.0f}%")
        if pf_parts:
            pf_txt = " · ".join(pf_parts)
            draw.text((x + 14, y + 76), pf_txt, font=f_meta, fill=TEXT_SECONDARY)

        temp_str = f"{gpu.temperature_c:.0f}°C" if gpu.temperature_c is not None else "--°C"
        draw.text((x + 14, y + 32), temp_str, font=f_temp, fill=_temp_color(gpu.temperature_c))

        util_str = (
            f"{gpu.utilization_percent:.0f}%" if gpu.utilization_percent is not None else "--%"
        )
        draw.text((x + 148, y + 38), util_str, font=f_pct, fill=TEXT_PRIMARY)

        vram_pct = gpu.vram_percent
        if vram_pct is None and gpu.memory_used_mb is not None and gpu.memory_total_mb:
            vram_pct = (gpu.memory_used_mb / gpu.memory_total_mb) * 100.0
        vram_txt = (
            f"VRAM {_format_mb_gb(gpu.memory_used_mb)}/{_format_mb_gb(gpu.memory_total_mb)}"
            if gpu.memory_total_mb
            else "VRAM --"
        )
        draw.text((x + 14, y + h - 34), vram_txt, font=f_meta, fill=VIOLET)
        _draw_progress_bar(
            draw,
            x + 14,
            y + h - 15,
            w - 220,
            8,
            vram_pct,
            fill_color=VIOLET,
        )

        sp_w = 186
        sp_h = h - 22
        _draw_sparkline(
            draw,
            x + w - sp_w - 12,
            y + 11,
            sp_w,
            sp_h,
            gpu.history,
            color=EMERALD,
        )
        draw.text((x + w - sp_w - 4, y + 16), "GPU %", font=_get_font("sans", 13), fill=TEXT_MUTED)

    def _draw_compact_gpu_card(
        self,
        draw: ImageDraw.ImageDraw,
        gpu: HudGpuStats,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        draw.rounded_rectangle(
            (x, y, x + w, y + h), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1
        )
        f_lbl = _get_font("sans_bold", 12)
        f_temp = _get_font("mono_bold", 28)
        f_pct = _get_font("mono_bold", 22)
        f_meta = _get_font("mono", 12)

        name = _truncate_text(draw, _compact_gpu_name(gpu.name), f_lbl, w - 20)
        draw.text((x + 12, y + 10), name, font=f_lbl, fill=EMERALD)

        temp_str = f"{gpu.temperature_c:.0f}°C" if gpu.temperature_c is not None else "--°C"
        draw.text((x + 12, y + 32), temp_str, font=f_temp, fill=_temp_color(gpu.temperature_c))

        util_str = (
            f"{gpu.utilization_percent:.0f}%" if gpu.utilization_percent is not None else "--%"
        )
        draw.text((x + 120, y + 36), util_str, font=f_pct, fill=TEXT_PRIMARY)

        vram_pct = gpu.vram_percent
        vram_txt = (
            f"VRAM {_format_mb_gb(gpu.memory_used_mb)}/{_format_mb_gb(gpu.memory_total_mb)}"
            if gpu.memory_total_mb
            else "VRAM --"
        )
        draw.text((x + 12, y + 78), vram_txt, font=f_meta, fill=VIOLET)
        _draw_progress_bar(draw, x + 12, y + 98, w - 24, 8, vram_pct, fill_color=VIOLET)

        if gpu.power_draw_w is not None:
            draw.text((x + 12, y + 114), f"{gpu.power_draw_w:.0f}W", font=f_meta, fill=TEXT_SECONDARY)

    def _draw_no_gpu_card(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        draw.rounded_rectangle(
            (x, y, x + w, y + h), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1
        )
        draw.text((x + 14, y + 10), "MEMORY HISTORY", font=_get_font("sans_bold", 13), fill=VIOLET)
        _draw_sparkline(
            draw,
            x + 14,
            y + 34,
            w - 28,
            h - 46,
            snap.mem_history,
            color=VIOLET,
        )

    def _draw_mem_disk_strip(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        gap = 10
        half_w = (w - gap) // 2
        f_lbl = _get_font("sans_bold", 12)
        f_val = _get_font("mono_bold", 14)

        draw.rounded_rectangle(
            (x, y, x + half_w, y + h), radius=9, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1
        )
        draw.text((x + 12, y + 8), "RAM", font=f_lbl, fill=TEXT_SECONDARY)
        mem_txt = (
            f"{_format_bytes_gb(snap.mem_used_bytes)}/{_format_bytes_gb(snap.mem_total_bytes)}"
            if snap.mem_total_bytes
            else (f"{snap.mem_usage_percent:.0f}%" if snap.mem_usage_percent is not None else "--")
        )
        mw = _text_width(draw, mem_txt, f_val)
        draw.text((x + half_w - 12 - mw, y + 7), mem_txt, font=f_val, fill=TEXT_PRIMARY)
        _draw_progress_bar(
            draw,
            x + 12,
            y + h - 18,
            half_w - 24,
            8,
            snap.mem_usage_percent,
            fill_color=CYAN,
        )

        dx = x + half_w + gap
        draw.rounded_rectangle(
            (dx, y, dx + half_w, y + h), radius=9, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1
        )
        draw.text((dx + 12, y + 8), "DISK", font=f_lbl, fill=TEXT_SECONDARY)
        disk_txt = (
            f"{snap.disk_usage_percent:.0f}% used"
            if snap.disk_usage_percent is not None
            else "--"
        )
        dw = _text_width(draw, disk_txt, f_val)
        draw.text((dx + half_w - 12 - dw, y + 7), disk_txt, font=f_val, fill=TEXT_PRIMARY)
        _draw_progress_bar(
            draw,
            dx + 12,
            y + h - 18,
            half_w - 24,
            8,
            snap.disk_usage_percent,
            fill_color=_usage_color(snap.disk_usage_percent),
        )

    # ------------------------------------------------------------------
    # View 5: Compact / High-Visibility Wall Display
    # ------------------------------------------------------------------

    def _draw_compact_body(
        self,
        draw: ImageDraw.ImageDraw,
        snap: HudSnapshot,
        w: int,
        h: int,
    ) -> None:
        top = 70
        body_h = h - top - 16
        gap = 16
        panel_w = (w - 32 - gap * 3) // 4
        f_lbl = _get_font("sans_bold", 16)
        f_huge = _get_font("mono_bold", 64)
        f_med = _get_font("sans_bold", 22)
        f_sub = _get_font("mono", 18)

        px = 16
        _draw_card(draw, px, top, panel_w, body_h, accent=CYAN)
        draw.text((px + 20, top + 18), "PIPELINE", font=f_lbl, fill=TEXT_SECONDARY)
        if snap.active_runs:
            run = snap.active_runs[0]
            draw.text((px + 20, top + 56), f"#{run.issue_number}", font=f_huge, fill=CYAN)
            draw.text(
                (px + 20, top + 148),
                run.current_phase.upper(),
                font=f_med,
                fill=EMERALD,
            )
            title = _truncate_text(draw, run.issue_title, f_sub, panel_w - 40)
            draw.text((px + 20, top + 190), title, font=f_sub, fill=TEXT_PRIMARY)
            tps = run.current_tps or run.avg_tps
            draw.text(
                (px + 20, top + body_h - 48),
                f"{tps:.1f} tok/s  ·  {_format_elapsed(run.started_at)}",
                font=f_sub,
                fill=TEXT_SECONDARY,
            )
        else:
            st_lbl, st_fg, _ = _status_style(snap.worker_state)
            draw.text((px + 20, top + 76), st_lbl, font=_get_font("mono_bold", 54), fill=st_fg)
            draw.text(
                (px + 20, top + 168),
                f"{snap.ready_count} ready · {snap.delivered_count} merged",
                font=f_sub,
                fill=TEXT_SECONDARY,
            )

        px += panel_w + gap
        _draw_card(
            draw,
            px,
            top,
            panel_w,
            body_h,
            accent=ROSE if snap.blocked_count > 0 else VIOLET,
        )
        draw.text((px + 20, top + 18), "QUEUE", font=f_lbl, fill=TEXT_SECONDARY)
        draw.text(
            (px + 20, top + 56),
            f"{snap.ready_count} RDY",
            font=_get_font("mono_bold", 48),
            fill=SKY,
        )
        draw.text(
            (px + 20, top + 132),
            f"{snap.review_count} PRs  ·  {snap.blocked_count} BLK",
            font=f_med,
            fill=ROSE if snap.blocked_count > 0 else TEXT_PRIMARY,
        )
        draw.text(
            (px + 20, top + body_h - 48),
            f"30d: {snap.delivered_count} merged ({snap.success_rate_pct:.0f}%)",
            font=f_sub,
            fill=EMERALD,
        )

        px += panel_w + gap
        _draw_card(draw, px, top, panel_w, body_h, accent=_temp_color(snap.cpu_temp_c))
        draw.text((px + 20, top + 18), "CPU", font=f_lbl, fill=SKY)
        cpu_t = f"{snap.cpu_temp_c:.0f}°C" if snap.cpu_temp_c is not None else "--°C"
        draw.text((px + 20, top + 56), cpu_t, font=f_huge, fill=_temp_color(snap.cpu_temp_c))
        cpu_u = f"LOAD {snap.cpu_usage_percent:.0f}%" if snap.cpu_usage_percent is not None else "LOAD --"
        draw.text((px + 20, top + 150), cpu_u, font=f_med, fill=TEXT_PRIMARY)
        _draw_progress_bar(
            draw, px + 20, top + 196, panel_w - 40, 14, snap.cpu_usage_percent, fill_color=SKY
        )
        mem_s = f"RAM {snap.mem_usage_percent:.0f}%" if snap.mem_usage_percent is not None else "RAM --"
        draw.text((px + 20, top + body_h - 48), mem_s, font=f_sub, fill=TEXT_SECONDARY)

        px += panel_w + gap
        gpu = snap.gpus[0] if snap.gpus else None
        _draw_card(
            draw,
            px,
            top,
            panel_w,
            body_h,
            accent=_temp_color(gpu.temperature_c if gpu else None),
        )
        gpu_title = _compact_gpu_name(gpu.name) if gpu else "GPU"
        draw.text(
            (px + 20, top + 18),
            _truncate_text(draw, gpu_title.upper(), f_lbl, panel_w - 40),
            font=f_lbl,
            fill=EMERALD,
        )
        if gpu is not None:
            gt = f"{gpu.temperature_c:.0f}°C" if gpu.temperature_c is not None else "--°C"
            draw.text((px + 20, top + 56), gt, font=f_huge, fill=_temp_color(gpu.temperature_c))
            gu = f"UTIL {gpu.utilization_percent:.0f}%" if gpu.utilization_percent is not None else "UTIL --"
            draw.text((px + 20, top + 150), gu, font=f_med, fill=TEXT_PRIMARY)
            _draw_progress_bar(
                draw, px + 20, top + 196, panel_w - 40, 14, gpu.vram_percent, fill_color=VIOLET
            )
            vram_s = (
                f"VRAM {_format_mb_gb(gpu.memory_used_mb)}/{_format_mb_gb(gpu.memory_total_mb)}"
                if gpu.memory_total_mb
                else "VRAM --"
            )
            draw.text((px + 20, top + body_h - 48), vram_s, font=f_sub, fill=VIOLET)
        else:
            draw.text((px + 20, top + 84), "NO GPU", font=_get_font("mono_bold", 48), fill=TEXT_MUTED)
            draw.text(
                (px + 20, top + body_h - 48),
                f"DISK {snap.disk_usage_percent:.0f}%" if snap.disk_usage_percent is not None else "",
                font=f_sub,
                fill=TEXT_SECONDARY,
            )
