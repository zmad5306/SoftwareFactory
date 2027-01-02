"""Native vertical (462x1920) portrait HUD renderer for vertically mounted Trofeo Vision 9.16" LCDs.

When the Trofeo Vision 9.16" bar is mounted vertically (`--rotate 90` or `--rotate 270`),
this module composes upright tall-tower layouts directly onto a 462x1920 canvas across
all 5 Jumbotron views (`cockpit`, `pipeline`, `queue`, `thermals`, `compact`).
The USB driver then transposes the upright 462x1920 frame by 90°/270° onto the panel's
physical 1920x462 wire framebuffer so the display reads crisp and upright on the glass.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from vibefab.hud.collector import HudActiveRun, HudGpuStats, HudRecentRun, HudSnapshot

if TYPE_CHECKING:
    from PIL import Image, ImageDraw

    from vibefab.hud.renderer import JumbotronIndicator


def render_portrait_frame(
    snapshot: HudSnapshot,
    *,
    active_view: str,
    clock_dt: datetime,
    jumbotron: JumbotronIndicator | None = None,
) -> Image.Image:
    """Render a native 462x1920 upright vertical HUD frame."""
    from PIL import Image, ImageDraw

    from vibefab.hud.renderer import BG_COLOR, DEFAULT_HEIGHT, DEFAULT_WIDTH

    w, h = DEFAULT_HEIGHT, DEFAULT_WIDTH  # 462 x 1920
    img = Image.new("RGB", (w, h), BG_COLOR)
    draw = ImageDraw.Draw(img)

    header_bottom = _draw_portrait_header(draw, snapshot, clock_dt, w, jumbotron=jumbotron)

    if active_view == "compact":
        _draw_portrait_compact(draw, snapshot, w, h, top=header_bottom + 14)
    elif active_view == "pipeline":
        _draw_portrait_pipeline(draw, snapshot, w, h, top=header_bottom + 14)
    elif active_view == "queue":
        _draw_portrait_queue(draw, snapshot, w, h, top=header_bottom + 14)
    elif active_view == "thermals":
        _draw_portrait_thermals(draw, snapshot, w, h, top=header_bottom + 14)
    else:
        _draw_portrait_cockpit(draw, snapshot, w, h, top=header_bottom + 14)

    return img


# ---------------------------------------------------------------------------
# Vertical Header (462px wide)
# ---------------------------------------------------------------------------


def _draw_portrait_header(
    draw: ImageDraw.ImageDraw,
    snap: HudSnapshot,
    clock_dt: datetime,
    w: int,
    *,
    jumbotron: JumbotronIndicator | None = None,
) -> int:
    from vibefab.hud.renderer import (
        _VIEW_LABELS,
        AMBER,
        AMBER_DIM,
        BORDER_BRIGHT,
        CARD_INNER_BG,
        CYAN,
        CYAN_DIM,
        EMERALD,
        EMERALD_DIM,
        HEADER_BG,
        ROSE,
        ROSE_DIM,
        TEXT_MUTED,
        TEXT_PRIMARY,
        TEXT_SECONDARY,
        VIOLET,
        VIOLET_DIM,
        _draw_pill,
        _format_uptime,
        _get_font,
        _status_style,
        _text_width,
        _truncate_text,
    )

    has_jb = jumbotron is not None and jumbotron.total_views > 1
    header_h = 188 if has_jb else 148
    draw.rectangle((0, 0, w, header_h), fill=HEADER_BG)
    draw.line((0, header_h, w, header_h), fill=BORDER_BRIGHT, width=1)

    # Row 1: Brand mark + crisp live clock
    draw.rounded_rectangle((14, 14, 20, 48), radius=3, fill=CYAN)
    draw.text((30, 16), "VIBEFAB", font=_get_font("sans_bold", 26), fill=TEXT_PRIMARY)

    clock_str = clock_dt.strftime("%H:%M:%S")
    f_clock = _get_font("mono_bold", 24)
    cw = _text_width(draw, clock_str, f_clock)
    draw.text((w - 16 - cw, 17), clock_str, font=f_clock, fill=TEXT_PRIMARY)

    # Row 2: Status pill + Daemon + Health
    f_pill = _get_font("sans_bold", 13)
    st_lbl, st_fg, st_bg = _status_style(snap.worker_state)
    px = 14
    py = 60
    px += _draw_pill(draw, px, py, st_lbl, fg=st_fg, bg=st_bg, font=f_pill, dot=True, height=28) + 8

    d_lbl = "DAEMON ON" if snap.daemon_running else "DAEMON OFF"
    d_fg = CYAN if snap.daemon_running else TEXT_MUTED
    d_bg = CYAN_DIM if snap.daemon_running else CARD_INNER_BG
    px += _draw_pill(draw, px, py, d_lbl, fg=d_fg, bg=d_bg, font=f_pill, height=28) + 8

    h_st = snap.health_status.lower()
    if h_st == "critical":
        h_lbl, h_fg, h_bg = f"CRIT ({snap.health_alert_count})", ROSE, ROSE_DIM
    elif h_st == "warning":
        h_lbl, h_fg, h_bg = f"WARN ({snap.health_alert_count})", AMBER, AMBER_DIM
    else:
        h_lbl, h_fg, h_bg = "HEALTH OK", EMERALD, EMERALD_DIM
    _draw_pill(draw, px, py, h_lbl, fg=h_fg, bg=h_bg, font=f_pill, height=28)

    # Row 3: Repo + profile + host/uptime
    repo_txt = _truncate_text(
        draw, snap.target_repo or "no-repo-configured", _get_font("mono_bold", 16), w - 120
    )
    draw.text((16, 102), repo_txt, font=_get_font("mono_bold", 16), fill=TEXT_PRIMARY)

    prof_lbl = snap.active_profile.upper()
    pw = _text_width(draw, prof_lbl, _get_font("sans_bold", 12)) + 20
    _draw_pill(
        draw,
        w - 16 - pw,
        98,
        prof_lbl,
        fg=VIOLET,
        bg=VIOLET_DIM,
        font=_get_font("sans_bold", 12),
        pad_x=10,
        height=24,
    )

    host_txt = f"{snap.hostname}  ·  UP {_format_uptime(snap.uptime_seconds)}"
    draw.text((16, 126), _truncate_text(draw, host_txt, _get_font("sans", 13), w - 32), font=_get_font("sans", 13), fill=TEXT_SECONDARY)

    # Row 4 (optional): Jumbotron slide pager bar + cyan dwell progress hairline
    if has_jb and jumbotron is not None:
        label = _VIEW_LABELS.get(jumbotron.view_name, jumbotron.view_name.upper())
        f_jb = _get_font("sans_bold", 13)
        tw = _text_width(draw, label, f_jb)
        dot_slot = 14
        dots_w = jumbotron.total_views * dot_slot - 4
        pill_w = dots_w + 14 + tw + 24
        jx = (w - pill_w) // 2
        jy = 152
        jh = 26
        draw.rounded_rectangle(
            (jx, jy, jx + pill_w, jy + jh),
            radius=jh // 2,
            fill=CARD_INNER_BG,
            outline=BORDER_BRIGHT,
            width=1,
        )
        dx = jx + 12
        cy = jy + jh // 2
        for i in range(jumbotron.total_views):
            if i == jumbotron.view_index:
                draw.rounded_rectangle((dx, cy - 4, dx + 10, cy + 4), radius=4, fill=CYAN)
            else:
                draw.ellipse((dx + 1, cy - 3, dx + 7, cy + 3), fill=TEXT_MUTED)
            dx += dot_slot
        bbox = draw.textbbox((0, 0), label, font=f_jb)
        th = bbox[3] - bbox[1]
        draw.text((dx + 6, jy + (jh - th) // 2 - bbox[1]), label, font=f_jb, fill=TEXT_PRIMARY)

        prog = max(0.0, min(1.0, jumbotron.progress))
        bar_w = int(w * prog)
        if bar_w > 0:
            draw.rectangle((0, header_h - 2, bar_w, header_h + 1), fill=CYAN)

    return header_h


# ---------------------------------------------------------------------------
# Shared Vertical Helpers
# ---------------------------------------------------------------------------


def _draw_phase_grid_2x4(
    draw: ImageDraw.ImageDraw,
    run: HudActiveRun,
    *,
    x: int,
    y: int,
    w: int,
    cell_h: int = 58,
) -> int:
    """Draw the 8-phase pipeline stepper as a clean 2-row x 4-column grid."""
    from vibefab.hud.renderer import (
        _PHASE_ALIASES,
        _PIPELINE_PHASES,
        BORDER_COLOR,
        CARD_INNER_BG,
        CYAN,
        CYAN_DIM,
        EMERALD,
        EMERALD_DIM,
        TEXT_MUTED,
        TEXT_PRIMARY,
        _draw_checkmark,
        _get_font,
        _text_width,
    )

    active_idx = _PHASE_ALIASES.get(run.current_phase.lower(), 0)
    completed_set = {_PHASE_ALIASES.get(p, -1) for p in run.completed_phases}
    gap = 8
    cols = 4
    cell_w = (w - gap * (cols - 1)) // cols
    f_idx = _get_font("mono_bold", 13)
    f_lbl = _get_font("sans_bold", 13)

    for i, (_, label) in enumerate(_PIPELINE_PHASES):
        row, col = divmod(i, cols)
        px = x + col * (cell_w + gap)
        py = y + row * (cell_h + gap)
        is_active = i == active_idx
        is_done = (i < active_idx) or (i in completed_set and not is_active)

        if is_active:
            bg, border, fg = CYAN_DIM, CYAN, TEXT_PRIMARY
        elif is_done:
            bg, border, fg = EMERALD_DIM, EMERALD, EMERALD
        else:
            bg, border, fg = CARD_INNER_BG, BORDER_COLOR, TEXT_MUTED

        draw.rounded_rectangle(
            (px, py, px + cell_w, py + cell_h),
            radius=9,
            fill=bg,
            outline=border,
            width=2 if is_active else 1,
        )
        cx = px + cell_w // 2
        top_cy = py + 17
        if is_done:
            _draw_checkmark(draw, cx, top_cy, color=EMERALD, size=6)
        elif is_active:
            draw.ellipse((cx - 5, top_cy - 5, cx + 5, top_cy + 5), fill=CYAN)
        else:
            m = str(i + 1)
            mw = _text_width(draw, m, f_idx)
            draw.text((cx - mw // 2, top_cy - 7), m, font=f_idx, fill=fg)

        lw = _text_width(draw, label, f_lbl)
        draw.text((cx - lw // 2, py + cell_h - 23), label, font=f_lbl, fill=fg)

    return cell_h * 2 + gap


def _draw_wrapped_title(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    x: int,
    y: int,
    w: int,
    font_size: int = 20,
    max_lines: int = 2,
) -> int:
    """Draw a clean word-wrapped title up to ``max_lines`` and return height used."""
    from vibefab.hud.renderer import TEXT_PRIMARY, _get_font, _text_width, _truncate_text

    font = _get_font("sans_bold", font_size)
    words = (text or "Untitled issue").split()
    lines: list[str] = []
    cur = ""
    for word in words:
        trial = f"{cur} {word}".strip()
        if _text_width(draw, trial, font) <= w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
                if len(lines) == max_lines - 1:
                    remaining = " ".join(words[words.index(word) :])
                    lines.append(_truncate_text(draw, remaining, font, w))
                    cur = ""
                    break
                cur = word
            else:
                lines.append(_truncate_text(draw, word, font, w))
                cur = ""
                if len(lines) >= max_lines:
                    break
    if cur and len(lines) < max_lines:
        lines.append(cur)

    line_h = font_size + 7
    for idx, line in enumerate(lines[:max_lines]):
        draw.text((x, y + idx * line_h), line, font=font, fill=TEXT_PRIMARY)
    return max(1, len(lines[:max_lines])) * line_h


def _draw_portrait_recent_row(
    draw: ImageDraw.ImageDraw,
    run: HudRecentRun,
    *,
    x: int,
    y: int,
    w: int,
    h: int = 58,
) -> None:
    from vibefab.hud.renderer import (
        CARD_INNER_BG,
        CYAN,
        TEXT_PRIMARY,
        TEXT_SECONDARY,
        _draw_pill,
        _format_tokens,
        _get_font,
        _status_style,
        _text_width,
        _truncate_text,
    )

    st_lbl, st_fg, st_bg = _status_style(run.final_status)
    draw.rounded_rectangle((x, y, x + w, y + h), radius=8, fill=CARD_INNER_BG)
    draw.ellipse((x + 12, y + 13, x + 20, y + 21), fill=st_fg)

    f_num = _get_font("mono_bold", 16)
    f_st = _get_font("sans_bold", 11)
    num_txt = f"#{run.issue_number}"
    draw.text((x + 28, y + 8), num_txt, font=f_num, fill=CYAN)

    st_w = _text_width(draw, st_lbl, f_st) + 18
    _draw_pill(
        draw,
        x + w - 10 - st_w,
        y + 7,
        st_lbl,
        fg=st_fg,
        bg=st_bg,
        font=f_st,
        pad_x=9,
        height=22,
    )

    meta_txt = (
        f"{('PR #' + str(run.pr_number)) if run.pr_number else ''}  "
        f"{_format_tokens(run.total_tokens)} tok  {run.avg_tps:.0f} t/s"
    ).strip()
    f_meta = _get_font("mono", 12)
    mw = _text_width(draw, meta_txt, f_meta)
    if mw + st_w + 110 < w:
        draw.text((x + w - 18 - st_w - mw, y + 11), meta_txt, font=f_meta, fill=TEXT_SECONDARY)

    title = _truncate_text(draw, run.issue_title or run.run_id, _get_font("sans", 14), w - 24)
    draw.text((x + 12, y + 34), title, font=_get_font("sans", 14), fill=TEXT_PRIMARY)


def _draw_portrait_gpu_card(
    draw: ImageDraw.ImageDraw,
    gpu: HudGpuStats,
    *,
    x: int,
    y: int,
    w: int,
    h: int,
    show_sparkline: bool = True,
) -> None:
    from vibefab.hud.renderer import (
        BORDER_COLOR,
        CARD_INNER_BG,
        EMERALD,
        TEXT_MUTED,
        TEXT_PRIMARY,
        TEXT_SECONDARY,
        VIOLET,
        _compact_gpu_name,
        _draw_progress_bar,
        _draw_sparkline,
        _format_mb_gb,
        _get_font,
        _temp_color,
        _text_width,
        _truncate_text,
    )

    draw.rounded_rectangle(
        (x, y, x + w, y + h), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1
    )
    name = _truncate_text(draw, f"GPU · {_compact_gpu_name(gpu.name)}", _get_font("sans_bold", 14), w - 120)
    draw.text((x + 14, y + 12), name, font=_get_font("sans_bold", 14), fill=EMERALD)

    if gpu.power_draw_w is not None:
        pwr = (
            f"{gpu.power_draw_w:.0f}/{gpu.power_limit_w:.0f}W"
            if gpu.power_limit_w
            else f"{gpu.power_draw_w:.0f}W"
        )
        pw = _text_width(draw, pwr, _get_font("mono_bold", 13))
        draw.text((x + w - 14 - pw, y + 13), pwr, font=_get_font("mono_bold", 13), fill=TEXT_SECONDARY)

    gt = f"{gpu.temperature_c:.0f}°C" if gpu.temperature_c is not None else "--°C"
    draw.text((x + 14, y + 36), gt, font=_get_font("mono_bold", 48), fill=_temp_color(gpu.temperature_c))

    gu = f"{gpu.utilization_percent:.0f}%" if gpu.utilization_percent is not None else "--%"
    draw.text((x + 205, y + 42), gu, font=_get_font("mono_bold", 38), fill=TEXT_PRIMARY)

    sub_parts: list[str] = []
    if gpu.fan_speed_percent is not None:
        sub_parts.append(f"FAN {gpu.fan_speed_percent:.0f}%")
    if gpu.clock_mhz is not None:
        sub_parts.append(f"{gpu.clock_mhz:.0f} MHz")
    if sub_parts:
        draw.text((x + 205, y + 88), " · ".join(sub_parts), font=_get_font("mono", 13), fill=TEXT_SECONDARY)

    # VRAM bar
    vram_pct = gpu.vram_percent
    if vram_pct is None and gpu.memory_used_mb is not None and gpu.memory_total_mb:
        vram_pct = (gpu.memory_used_mb / gpu.memory_total_mb) * 100.0
    vram_lbl = (
        f"VRAM  {_format_mb_gb(gpu.memory_used_mb)} / {_format_mb_gb(gpu.memory_total_mb)}"
        + (f"  ({vram_pct:.0f}%)" if vram_pct is not None else "")
        if gpu.memory_total_mb
        else "VRAM --"
    )
    draw.text((x + 14, y + 112), vram_lbl, font=_get_font("mono_bold", 14), fill=VIOLET)
    _draw_progress_bar(draw, x + 14, y + 134, w - 28, 12, vram_pct, fill_color=VIOLET)

    if show_sparkline and h >= 210:
        sp_y = y + 160
        sp_h = h - 174
        _draw_sparkline(draw, x + 14, sp_y, w - 28, sp_h, gpu.history, color=EMERALD)
        draw.text((x + 24, sp_y + 8), "GPU UTILIZATION %", font=_get_font("sans_bold", 11), fill=TEXT_MUTED)


# ---------------------------------------------------------------------------
# Vertical View 1: Master Tower Cockpit (462x1920)
# ---------------------------------------------------------------------------


def _draw_portrait_cockpit(
    draw: ImageDraw.ImageDraw,
    snap: HudSnapshot,
    w: int,
    h: int,
    *,
    top: int,
) -> None:
    from vibefab.hud.renderer import (
        AMBER,
        AMBER_DIM,
        BORDER_BRIGHT,
        BORDER_COLOR,
        CARD_INNER_BG,
        CYAN,
        CYAN_DIM,
        EMERALD,
        EMERALD_DIM,
        ROSE,
        SKY,
        TEXT_MUTED,
        TEXT_PRIMARY,
        TEXT_SECONDARY,
        VIOLET,
        VIOLET_DIM,
        _draw_card,
        _draw_pill,
        _draw_progress_bar,
        _draw_sparkline,
        _format_bytes_gb,
        _format_elapsed,
        _format_tokens,
        _get_font,
        _temp_color,
        _text_width,
        _truncate_text,
        _usage_color,
    )

    x = 14
    cw = w - 28  # 434px
    y = top

    # --- Card 1: Active Pipeline (~540px) ---
    pipe_h = 540
    _draw_card(
        draw,
        x,
        y,
        cw,
        pipe_h,
        accent=EMERALD if snap.active_runs else (AMBER if snap.paused else BORDER_BRIGHT),
    )
    draw.text((x + 16, y + 14), "ACTIVE PIPELINE", font=_get_font("sans_bold", 14), fill=TEXT_SECONDARY)
    slot_txt = f"{len(snap.active_runs)}/{snap.max_parallel} WORKERS"
    sw = _text_width(draw, slot_txt, _get_font("mono_bold", 14))
    draw.text((x + cw - 16 - sw, y + 14), slot_txt, font=_get_font("mono_bold", 14), fill=CYAN if snap.active_runs else TEXT_MUTED)
    draw.line((x + 14, y + 40, x + cw - 14, y + 40), fill=BORDER_COLOR, width=1)

    if not snap.active_runs:
        _draw_portrait_idle_panel(draw, snap, x=x + 14, y=y + 52, w=cw - 28, h=pipe_h - 66)
    elif len(snap.active_runs) == 1:
        run = snap.active_runs[0]
        iy = y + 52
        draw.text((x + 16, iy), f"#{run.issue_number}", font=_get_font("mono_bold", 28), fill=CYAN)
        # Tier pill right-aligned on issue row
        tier_fg = VIOLET if run.active_tier == "frontier" else EMERALD
        tier_bg = VIOLET_DIM if run.active_tier == "frontier" else EMERALD_DIM
        m_lbl = _truncate_text(
            draw, f"{run.active_tier.upper()} · {run.active_model or 'default'}", _get_font("sans_bold", 12), 260
        )
        mw = _text_width(draw, m_lbl, _get_font("sans_bold", 12)) + 20
        _draw_pill(draw, x + cw - 16 - mw, iy + 3, m_lbl, fg=tier_fg, bg=tier_bg, font=_get_font("sans_bold", 12), pad_x=10, height=26)

        th = _draw_wrapped_title(draw, run.issue_title, x=x + 16, y=iy + 38, w=cw - 32, font_size=20, max_lines=2)
        act_y = iy + 46 + th
        draw.text(
            (x + 16, act_y),
            _truncate_text(draw, run.current_action or f"Phase: {run.current_phase}", _get_font("sans", 15), cw - 32),
            font=_get_font("sans", 15),
            fill=TEXT_SECONDARY,
        )

        pill_y = act_y + 28
        ppx = x + 16
        if run.streaming_state == "generating":
            ppx += _draw_pill(draw, ppx, pill_y, "STREAMING", fg=CYAN, bg=CYAN_DIM, font=_get_font("sans_bold", 12), height=24, dot=True) + 8
        if run.rework_cycles > 0:
            _draw_pill(draw, ppx, pill_y, f"REWORK {run.rework_cycles}/{max(1, run.max_rework_cycles)}", fg=AMBER, bg=AMBER_DIM, font=_get_font("sans_bold", 12), height=24)

        step_y = pill_y + 38
        _draw_phase_grid_2x4(draw, run, x=x + 16, y=step_y, w=cw - 32, cell_h=58)

        # 2x2 metric tiles at bottom of pipeline card
        my = y + pipe_h - 178
        gap = 10
        mw2 = (cw - 32 - gap) // 2
        mh2 = 76
        tps = run.current_tps if run.current_tps > 0 else run.avg_tps
        step_str = f"{run.current_step}/{run.max_steps}" if run.max_steps else str(run.current_step)
        tiles = [
            ("STEP", step_str, run.current_phase.upper(), SKY),
            ("SPEED", f"{tps:.1f} t/s" if tps > 0 else "--", "live generation", CYAN),
            ("TOKENS", _format_tokens(run.total_tokens), f"${run.estimated_cost_usd:.3f} cost", TEXT_PRIMARY),
            ("ELAPSED", _format_elapsed(run.started_at), "wall time", EMERALD),
        ]
        for idx, (lbl, val, sub, col) in enumerate(tiles):
            r, c = divmod(idx, 2)
            bx = x + 16 + c * (mw2 + gap)
            by = my + r * (mh2 + gap)
            draw.rounded_rectangle((bx, by, bx + mw2, by + mh2), radius=9, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
            draw.text((bx + 12, by + 8), lbl, font=_get_font("sans_bold", 11), fill=TEXT_MUTED)
            draw.text((bx + 12, by + 26), val, font=_get_font("mono_bold", 22), fill=col)
            draw.text((bx + 12, by + 54), sub, font=_get_font("sans", 11), fill=TEXT_SECONDARY)
    else:
        _draw_portrait_parallel_stack(draw, snap.active_runs, x=x + 14, y=y + 52, w=cw - 28, h=pipe_h - 66)

    # --- Card 2: Queue & KPIs (~470px) ---
    y += pipe_h + 14
    q_h = 468
    _draw_card(draw, x, y, cw, q_h, accent=ROSE if snap.blocked_count > 0 else CYAN)
    draw.text((x + 16, y + 14), "QUEUE & THROUGHPUT", font=_get_font("sans_bold", 14), fill=TEXT_SECONDARY)
    pr_txt = f"{snap.open_pr_count} OPEN PRs"
    prw = _text_width(draw, pr_txt, _get_font("mono_bold", 14))
    draw.text((x + cw - 16 - prw, y + 14), pr_txt, font=_get_font("mono_bold", 14), fill=VIOLET)
    draw.line((x + 14, y + 40, x + cw - 14, y + 40), fill=BORDER_COLOR, width=1)

    gap = 10
    tw = (cw - 32 - gap * 3) // 4
    ty = y + 52
    th_box = 82
    buckets = [
        ("READY", snap.ready_count, SKY),
        ("ACTIVE", snap.in_progress_count, CYAN),
        ("REVIEW", snap.review_count, VIOLET),
        ("BLOCKED", snap.blocked_count, ROSE if snap.blocked_count > 0 else TEXT_MUTED),
    ]
    for i, (lbl, cnt, col) in enumerate(buckets):
        bx = x + 16 + i * (tw + gap)
        outline = ROSE if (lbl == "BLOCKED" and cnt > 0) else BORDER_COLOR
        draw.rounded_rectangle((bx, ty, bx + tw, ty + th_box), radius=9, fill=CARD_INNER_BG, outline=outline, width=2 if outline == ROSE else 1)
        draw.rounded_rectangle((bx + 8, ty, bx + tw - 8, ty + 3), radius=1, fill=col)
        draw.text((bx + 10, ty + 10), lbl, font=_get_font("sans_bold", 11), fill=TEXT_SECONDARY)
        draw.text((bx + 10, ty + 32), str(cnt), font=_get_font("mono_bold", 32), fill=col)

    # 3 KPI tiles row
    ky = ty + th_box + 12
    kh = 84
    kw = (cw - 32 - gap * 2) // 3
    kpis = [
        ("MERGED 30D", str(snap.delivered_count), f"{snap.success_rate_pct:.0f}% ok", EMERALD),
        ("AVG SPEED", f"{snap.avg_tps:.1f}" if snap.avg_tps > 0 else "--", f"{snap.local_share_pct:.0f}% local", CYAN),
        ("COST/SAVED", f"${snap.actual_cost_usd:.2f}", f"+${snap.net_savings_usd:.0f} saved", EMERALD if snap.net_savings_usd > 0 else SKY),
    ]
    for i, (lbl, val, sub, col) in enumerate(kpis):
        kx = x + 16 + i * (kw + gap)
        draw.rounded_rectangle((kx, ky, kx + kw, ky + kh), radius=9, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
        draw.text((kx + 10, ky + 9), lbl, font=_get_font("sans_bold", 11), fill=TEXT_MUTED)
        draw.text((kx + 10, ky + 28), val, font=_get_font("mono_bold", 22), fill=col)
        draw.text((kx + 10, ky + 60), sub, font=_get_font("sans", 11), fill=TEXT_SECONDARY)

    # Recent runs (3 stacked)
    ry = ky + kh + 14
    draw.text((x + 16, ry), "RECENT RUNS", font=_get_font("sans_bold", 12), fill=TEXT_MUTED)
    ry += 20
    if snap.recent_runs:
        for rr in snap.recent_runs[:3]:
            _draw_portrait_recent_row(draw, rr, x=x + 16, y=ry, w=cw - 32, h=58)
            ry += 66
    else:
        draw.text((x + 16, ry + 12), "No completed runs recorded yet.", font=_get_font("sans", 15), fill=TEXT_MUTED)

    # --- Card 3: Server Thermals & Compute (fills remaining height to bottom) ---
    y += q_h + 14
    hw_h = max(460, h - y - 14)
    max_temp = max(
        [t for t in [snap.cpu_temp_c, *(g.temperature_c for g in snap.gpus)] if t is not None],
        default=None,
    )
    _draw_card(draw, x, y, cw, hw_h, accent=_temp_color(max_temp))
    draw.text((x + 16, y + 14), "SERVER THERMALS & COMPUTE", font=_get_font("sans_bold", 14), fill=TEXT_SECONDARY)
    if snap.cpu_load_avg:
        lt = f"LOAD {snap.cpu_load_avg[0]:.2f}"
        lw = _text_width(draw, lt, _get_font("mono_bold", 14))
        draw.text((x + cw - 16 - lw, y + 14), lt, font=_get_font("mono_bold", 14), fill=TEXT_SECONDARY)
    draw.line((x + 14, y + 40, x + cw - 14, y + 40), fill=BORDER_COLOR, width=1)

    # CPU block
    cy = y + 52
    cpu_h = 190
    draw.rounded_rectangle((x + 16, cy, x + cw - 16, cy + cpu_h), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
    hdr = " · ".join(
        p
        for p in (
            "CPU",
            f"{snap.cpu_cores}T" if snap.cpu_cores else "",
            f"{snap.cpu_freq_mhz / 1000.0:.2f} GHz" if snap.cpu_freq_mhz else "",
        )
        if p
    )
    draw.text((x + 30, cy + 12), hdr, font=_get_font("sans_bold", 14), fill=SKY)
    ct = f"{snap.cpu_temp_c:.0f}°C" if snap.cpu_temp_c is not None else "--°C"
    draw.text((x + 30, cy + 36), ct, font=_get_font("mono_bold", 46), fill=_temp_color(snap.cpu_temp_c))
    cu = f"{snap.cpu_usage_percent:.0f}%" if snap.cpu_usage_percent is not None else "--%"
    draw.text((x + 215, cy + 44), cu, font=_get_font("mono_bold", 34), fill=TEXT_PRIMARY)
    _draw_progress_bar(draw, x + 30, cy + 96, cw - 60, 10, snap.cpu_usage_percent, fill_color=_usage_color(snap.cpu_usage_percent))
    _draw_sparkline(draw, x + 30, cy + 116, cw - 60, 62, snap.cpu_history, color=SKY)

    # GPU block
    gy = cy + cpu_h + 12
    gpu_h = max(210, hw_h - (gy - y) - 102)
    if snap.gpus:
        _draw_portrait_gpu_card(draw, snap.gpus[0], x=x + 16, y=gy, w=cw - 32, h=gpu_h, show_sparkline=True)
    else:
        draw.rounded_rectangle((x + 16, gy, x + cw - 16, gy + gpu_h), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
        draw.text((x + 30, gy + 14), "MEMORY HISTORY", font=_get_font("sans_bold", 13), fill=VIOLET)
        _draw_sparkline(draw, x + 30, gy + 42, cw - 60, gpu_h - 56, snap.mem_history, color=VIOLET)

    # RAM & Disk footer strip
    my = y + hw_h - 86
    mh = 72
    hw2 = (cw - 32 - 10) // 2
    draw.rounded_rectangle((x + 16, my, x + 16 + hw2, my + mh), radius=9, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
    draw.text((x + 28, my + 10), "RAM", font=_get_font("sans_bold", 12), fill=TEXT_SECONDARY)
    ram_s = (
        f"{_format_bytes_gb(snap.mem_used_bytes)}/{_format_bytes_gb(snap.mem_total_bytes)}"
        if snap.mem_total_bytes
        else (f"{snap.mem_usage_percent:.0f}%" if snap.mem_usage_percent is not None else "--")
    )
    rw_t = _text_width(draw, ram_s, _get_font("mono_bold", 14))
    draw.text((x + 16 + hw2 - 12 - rw_t, my + 9), ram_s, font=_get_font("mono_bold", 14), fill=TEXT_PRIMARY)
    _draw_progress_bar(draw, x + 28, my + mh - 20, hw2 - 24, 10, snap.mem_usage_percent, fill_color=CYAN)

    dx = x + 16 + hw2 + 10
    draw.rounded_rectangle((dx, my, dx + hw2, my + mh), radius=9, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
    draw.text((dx + 12, my + 10), "DISK", font=_get_font("sans_bold", 12), fill=TEXT_SECONDARY)
    ds = f"{snap.disk_usage_percent:.0f}% used" if snap.disk_usage_percent is not None else "--"
    dw_t = _text_width(draw, ds, _get_font("mono_bold", 14))
    draw.text((dx + hw2 - 12 - dw_t, my + 9), ds, font=_get_font("mono_bold", 14), fill=TEXT_PRIMARY)
    _draw_progress_bar(draw, dx + 12, my + mh - 20, hw2 - 24, 10, snap.disk_usage_percent, fill_color=_usage_color(snap.disk_usage_percent))


# ---------------------------------------------------------------------------
# Vertical View 2: Pipeline Mission Control (462x1920)
# ---------------------------------------------------------------------------


def _draw_portrait_pipeline(
    draw: ImageDraw.ImageDraw,
    snap: HudSnapshot,
    w: int,
    h: int,
    *,
    top: int,
) -> None:
    from vibefab.hud.renderer import (
        AMBER,
        BORDER_COLOR,
        CARD_INNER_BG,
        CYAN,
        CYAN_DIM,
        EMERALD,
        EMERALD_DIM,
        SKY,
        TEXT_MUTED,
        TEXT_PRIMARY,
        TEXT_SECONDARY,
        VIOLET,
        VIOLET_DIM,
        _draw_card,
        _draw_pill,
        _format_elapsed,
        _format_mb_gb,
        _format_tokens,
        _get_font,
        _temp_color,
        _text_width,
        _truncate_text,
    )

    x = 14
    cw = w - 28
    y = top

    # Main Pipeline Card
    pipe_h = 980
    _draw_card(draw, x, y, cw, pipe_h, accent=EMERALD if snap.active_runs else SKY)
    draw.text((x + 16, y + 16), "PIPELINE MISSION CONTROL", font=_get_font("sans_bold", 15), fill=TEXT_SECONDARY)
    slot_txt = f"{len(snap.active_runs)}/{snap.max_parallel} WORKERS"
    sw = _text_width(draw, slot_txt, _get_font("mono_bold", 15))
    draw.text((x + cw - 16 - sw, y + 16), slot_txt, font=_get_font("mono_bold", 15), fill=CYAN)
    draw.line((x + 14, y + 44, x + cw - 14, y + 44), fill=BORDER_COLOR, width=1)

    if not snap.active_runs:
        _draw_portrait_idle_panel(draw, snap, x=x + 14, y=y + 58, w=cw - 28, h=pipe_h - 74)
    elif len(snap.active_runs) == 1:
        run = snap.active_runs[0]
        iy = y + 60
        draw.text((x + 16, iy), f"ISSUE #{run.issue_number}", font=_get_font("mono_bold", 34), fill=CYAN)
        th = _draw_wrapped_title(draw, run.issue_title, x=x + 16, y=iy + 48, w=cw - 32, font_size=24, max_lines=3)
        act_y = iy + 62 + th
        draw.rounded_rectangle((x + 16, act_y, x + cw - 16, act_y + 72), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
        draw.text((x + 28, act_y + 10), "CURRENT ACTION", font=_get_font("sans_bold", 11), fill=TEXT_MUTED)
        draw.text(
            (x + 28, act_y + 32),
            _truncate_text(draw, run.current_action or f"Executing {run.current_phase}", _get_font("sans", 16), cw - 56),
            font=_get_font("sans", 16),
            fill=TEXT_PRIMARY,
        )

        py = act_y + 88
        px = x + 16
        tier_fg = VIOLET if run.active_tier == "frontier" else EMERALD
        tier_bg = VIOLET_DIM if run.active_tier == "frontier" else EMERALD_DIM
        px += _draw_pill(draw, px, py, f"{run.active_tier.upper()} · {run.active_model or 'default'}", fg=tier_fg, bg=tier_bg, font=_get_font("sans_bold", 13), height=28) + 10
        if run.streaming_state == "generating":
            _draw_pill(draw, px, py, "STREAMING", fg=CYAN, bg=CYAN_DIM, font=_get_font("sans_bold", 13), height=28, dot=True)

        step_y = py + 46
        step_h = _draw_phase_grid_2x4(draw, run, x=x + 16, y=step_y, w=cw - 32, cell_h=82)

        # Live Metrics 2x3 grid
        my = step_y + step_h + 24
        gap = 12
        mw = (cw - 32 - gap) // 2
        mh = 104
        tps = run.current_tps if run.current_tps > 0 else run.avg_tps
        step_str = f"{run.current_step}/{run.max_steps}" if run.max_steps else str(run.current_step)
        tiles = [
            ("ACTIVE STEP", step_str, run.current_phase.upper(), SKY),
            ("LIVE SPEED", f"{tps:.1f}" if tps > 0 else "--", "tokens / sec", CYAN),
            ("AVG SPEED", f"{run.avg_tps:.1f}" if run.avg_tps > 0 else "--", "run average", EMERALD),
            ("TOKENS USED", _format_tokens(run.total_tokens), "prompt + completion", TEXT_PRIMARY),
            ("ELAPSED TIME", _format_elapsed(run.started_at), "wall clock", VIOLET),
            ("REWORK / COST", f"RW {run.rework_cycles}", f"${run.estimated_cost_usd:.3f} spend", AMBER if run.rework_cycles else EMERALD),
        ]
        for idx, (lbl, val, sub, col) in enumerate(tiles):
            r, c = divmod(idx, 2)
            bx = x + 16 + c * (mw + gap)
            by = my + r * (mh + gap)
            if by + mh > y + pipe_h - 14:
                break
            draw.rounded_rectangle((bx, by, bx + mw, by + mh), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
            draw.text((bx + 14, by + 10), lbl, font=_get_font("sans_bold", 12), fill=TEXT_MUTED)
            draw.text((bx + 14, by + 34), val, font=_get_font("mono_bold", 28), fill=col)
            draw.text((bx + 14, by + 74), sub, font=_get_font("sans", 12), fill=TEXT_SECONDARY)
    else:
        _draw_portrait_parallel_stack(draw, snap.active_runs, x=x + 14, y=y + 58, w=cw - 28, h=pipe_h - 74)

    # Bottom Card: Compute Vitals + Recent Runs
    y += pipe_h + 14
    bot_h = max(400, h - y - 14)
    _draw_card(draw, x, y, cw, bot_h, accent=CYAN)
    draw.text((x + 16, y + 14), "LIVE COMPUTE & RECENT RUNS", font=_get_font("sans_bold", 14), fill=TEXT_SECONDARY)
    draw.line((x + 14, y + 40, x + cw - 14, y + 40), fill=BORDER_COLOR, width=1)

    gpu = snap.gpus[0] if snap.gpus else None
    gap = 10
    mw = (cw - 32 - gap * 2) // 3
    my = y + 54
    mh = 102
    vitals = [
        ("CPU", f"{snap.cpu_temp_c:.0f}°C" if snap.cpu_temp_c is not None else "--°C", f"{snap.cpu_usage_percent:.0f}% load" if snap.cpu_usage_percent is not None else "--", _temp_color(snap.cpu_temp_c)),
        ("GPU", f"{gpu.temperature_c:.0f}°C" if (gpu and gpu.temperature_c is not None) else "--°C", f"{gpu.utilization_percent:.0f}% util" if (gpu and gpu.utilization_percent is not None) else "no gpu", _temp_color(gpu.temperature_c if gpu else None)),
        ("VRAM", f"{gpu.vram_percent:.0f}%" if (gpu and gpu.vram_percent is not None) else "--", f"{_format_mb_gb(gpu.memory_used_mb)}/{_format_mb_gb(gpu.memory_total_mb)}" if (gpu and gpu.memory_total_mb) else "--", VIOLET),
    ]
    for i, (lbl, val, sub, col) in enumerate(vitals):
        vx = x + 16 + i * (mw + gap)
        draw.rounded_rectangle((vx, my, vx + mw, my + mh), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
        draw.text((vx + 12, my + 10), lbl, font=_get_font("sans_bold", 12), fill=TEXT_MUTED)
        draw.text((vx + 12, my + 32), val, font=_get_font("mono_bold", 28), fill=col)
        draw.text((vx + 12, my + 72), sub, font=_get_font("sans", 12), fill=TEXT_SECONDARY)

    ry = my + mh + 20
    draw.text((x + 16, ry), "RECENT RUNS", font=_get_font("sans_bold", 12), fill=TEXT_MUTED)
    ry += 22
    for rr in snap.recent_runs[:5]:
        if ry + 62 > y + bot_h - 12:
            break
        _draw_portrait_recent_row(draw, rr, x=x + 16, y=ry, w=cw - 32, h=62)
        ry += 70


# ---------------------------------------------------------------------------
# Vertical View 3: Queue & Delivery Analytics (462x1920)
# ---------------------------------------------------------------------------


def _draw_portrait_queue(
    draw: ImageDraw.ImageDraw,
    snap: HudSnapshot,
    w: int,
    h: int,
    *,
    top: int,
) -> None:
    from vibefab.hud.renderer import (
        BORDER_COLOR,
        CARD_INNER_BG,
        CYAN,
        EMERALD,
        ROSE,
        SKY,
        TEXT_MUTED,
        TEXT_PRIMARY,
        TEXT_SECONDARY,
        VIOLET,
        _draw_card,
        _get_font,
    )

    x = 14
    cw = w - 28
    y = top

    # Top 2x2 Queue Buckets + Full-width Delivered Banner
    gap = 12
    hw = (cw - gap) // 2
    bh = 126
    buckets = [
        ("READY QUEUE", snap.ready_count, "eligible & rework", SKY),
        ("IN PROGRESS", snap.in_progress_count, f"{len(snap.active_runs)}/{snap.max_parallel} workers", CYAN),
        ("READY FOR MERGE", snap.review_count, f"{snap.open_pr_count} open PRs", VIOLET),
        ("BLOCKED / HUMAN", snap.blocked_count, "needs attention" if snap.blocked_count else "all clear", ROSE if snap.blocked_count else EMERALD),
    ]
    for idx, (lbl, cnt, sub, col) in enumerate(buckets):
        r, c = divmod(idx, 2)
        bx = x + c * (hw + gap)
        by = y + r * (bh + gap)
        _draw_card(draw, bx, by, hw, bh, accent=col)
        draw.text((bx + 16, by + 14), lbl, font=_get_font("sans_bold", 12), fill=TEXT_SECONDARY)
        draw.text((bx + 16, by + 36), str(cnt), font=_get_font("mono_bold", 48), fill=col)
        draw.text((bx + 16, by + bh - 28), sub, font=_get_font("sans", 13), fill=TEXT_SECONDARY)

    y += bh * 2 + gap * 2

    # Delivered 30d Hero Banner
    del_h = 112
    _draw_card(draw, x, y, cw, del_h, accent=EMERALD)
    draw.text((x + 18, y + 14), "DELIVERED (30 DAYS)", font=_get_font("sans_bold", 13), fill=TEXT_SECONDARY)
    draw.text((x + 18, y + 38), str(snap.delivered_count), font=_get_font("mono_bold", 54), fill=EMERALD)
    draw.text((x + 150, y + 48), f"{snap.success_rate_pct:.0f}% success rate", font=_get_font("sans_bold", 22), fill=TEXT_PRIMARY)
    draw.text((x + 150, y + 78), f"{snap.open_pr_count} open PRs awaiting merge", font=_get_font("sans", 14), fill=TEXT_SECONDARY)

    # 30-Day Economics 2x2
    y += del_h + 14
    ec_h = 280
    _draw_card(draw, x, y, cw, ec_h, accent=CYAN)
    draw.text((x + 16, y + 14), "30-DAY ECONOMICS & VELOCITY", font=_get_font("sans_bold", 14), fill=TEXT_SECONDARY)
    draw.line((x + 14, y + 40, x + cw - 14, y + 40), fill=BORDER_COLOR, width=1)

    ew = (cw - 32 - gap) // 2
    eh = 102
    econ = [
        ("AVG SPEED", f"{snap.avg_tps:.1f} t/s" if snap.avg_tps > 0 else "--", "local velocity", CYAN),
        ("LOCAL SHARE", f"{snap.local_share_pct:.1f}%", "zero-API tokens", SKY),
        ("ACTUAL SPEND", f"${snap.actual_cost_usd:.2f}", "30d API spend", TEXT_PRIMARY),
        ("NET SAVINGS", f"${snap.net_savings_usd:.2f}", "vs frontier-only", EMERALD),
    ]
    for idx, (lbl, val, sub, col) in enumerate(econ):
        r, c = divmod(idx, 2)
        ex = x + 16 + c * (ew + gap)
        ey = y + 52 + r * (eh + gap)
        draw.rounded_rectangle((ex, ey, ex + ew, ey + eh), radius=9, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
        draw.text((ex + 12, ey + 10), lbl, font=_get_font("sans_bold", 11), fill=TEXT_MUTED)
        draw.text((ex + 12, ey + 30), val, font=_get_font("mono_bold", 26), fill=col)
        draw.text((ex + 12, ey + 72), sub, font=_get_font("sans", 12), fill=TEXT_SECONDARY)

    # Expanded Recent Factory Runs List
    y += ec_h + 14
    runs_h = max(360, h - y - 14)
    _draw_card(draw, x, y, cw, runs_h, accent=VIOLET)
    draw.text((x + 16, y + 14), "RECENT FACTORY RUNS", font=_get_font("sans_bold", 14), fill=TEXT_SECONDARY)
    draw.line((x + 14, y + 40, x + cw - 14, y + 40), fill=BORDER_COLOR, width=1)

    ry = y + 54
    if not snap.recent_runs:
        draw.text((x + 16, ry + 14), "No completed runs recorded yet.", font=_get_font("sans", 16), fill=TEXT_MUTED)
        return
    for rr in snap.recent_runs[:8]:
        if ry + 64 > y + runs_h - 14:
            break
        _draw_portrait_recent_row(draw, rr, x=x + 16, y=ry, w=cw - 32, h=64)
        ry += 72


# ---------------------------------------------------------------------------
# Vertical View 4: Master Server Thermals Tower (462x1920)
# ---------------------------------------------------------------------------


def _draw_portrait_thermals(
    draw: ImageDraw.ImageDraw,
    snap: HudSnapshot,
    w: int,
    h: int,
    *,
    top: int,
) -> None:
    from vibefab.hud.renderer import (
        BORDER_COLOR,
        CARD_INNER_BG,
        CYAN,
        EMERALD,
        SKY,
        TEXT_MUTED,
        TEXT_PRIMARY,
        TEXT_SECONDARY,
        VIOLET,
        _draw_card,
        _draw_progress_bar,
        _draw_sparkline,
        _format_bytes_gb,
        _get_font,
        _temp_color,
        _text_width,
        _usage_color,
    )

    x = 14
    cw = w - 28
    y = top

    # Card 1: Master CPU Thermals + Big Sparkline (440px)
    cpu_h = 440
    _draw_card(draw, x, y, cw, cpu_h, accent=_temp_color(snap.cpu_temp_c))
    draw.text((x + 18, y + 14), "CPU THERMALS & LOAD", font=_get_font("sans_bold", 15), fill=SKY)
    if snap.cpu_load_avg:
        lt = f"LOAD {snap.cpu_load_avg[0]:.2f}"
        lw = _text_width(draw, lt, _get_font("mono_bold", 14))
        draw.text((x + cw - 18 - lw, y + 15), lt, font=_get_font("mono_bold", 14), fill=TEXT_SECONDARY)
    draw.line((x + 14, y + 42, x + cw - 14, y + 42), fill=BORDER_COLOR, width=1)

    ct = f"{snap.cpu_temp_c:.0f}°C" if snap.cpu_temp_c is not None else "--°C"
    draw.text((x + 18, y + 58), ct, font=_get_font("mono_bold", 72), fill=_temp_color(snap.cpu_temp_c))
    cu = f"{snap.cpu_usage_percent:.0f}%" if snap.cpu_usage_percent is not None else "--%"
    draw.text((x + 250, y + 66), cu, font=_get_font("mono_bold", 54), fill=TEXT_PRIMARY)

    sub_p = []
    if snap.cpu_cores:
        sub_p.append(f"{snap.cpu_cores} threads")
    if snap.cpu_freq_mhz:
        sub_p.append(f"{snap.cpu_freq_mhz / 1000.0:.2f} GHz")
    if sub_p:
        draw.text((x + 18, y + 150), "  ·  ".join(sub_p), font=_get_font("sans", 16), fill=TEXT_SECONDARY)

    _draw_progress_bar(draw, x + 18, y + 184, cw - 36, 16, snap.cpu_usage_percent, fill_color=_usage_color(snap.cpu_usage_percent))
    _draw_sparkline(draw, x + 18, y + 216, cw - 36, cpu_h - 234, snap.cpu_history, color=SKY)
    draw.text((x + 30, y + 226), "CPU UTILIZATION HISTORY", font=_get_font("sans_bold", 12), fill=TEXT_MUTED)

    # Card 2: Master GPU Thermals + VRAM + Big Sparkline (540px)
    y += cpu_h + 14
    gpu_h = 540
    gpu = snap.gpus[0] if snap.gpus else None
    _draw_card(draw, x, y, cw, gpu_h, accent=_temp_color(gpu.temperature_c if gpu else None))
    draw.text((x + 18, y + 14), "GPU COMPUTE & VRAM", font=_get_font("sans_bold", 15), fill=EMERALD)
    draw.line((x + 14, y + 42, x + cw - 14, y + 42), fill=BORDER_COLOR, width=1)
    if gpu is not None:
        _draw_portrait_gpu_card(draw, gpu, x=x + 14, y=y + 54, w=cw - 28, h=gpu_h - 68, show_sparkline=True)
    else:
        draw.text((x + 20, y + 90), "NO DISCRETE GPU", font=_get_font("sans_bold", 26), fill=TEXT_MUTED)
        _draw_sparkline(draw, x + 18, y + 150, cw - 36, gpu_h - 168, snap.mem_history, color=VIOLET)

    # Card 3: RAM, Disk & Active Inference Banner (fills remaining height)
    y += gpu_h + 14
    mem_h = max(360, h - y - 14)
    _draw_card(draw, x, y, cw, mem_h, accent=CYAN)
    draw.text((x + 18, y + 14), "MEMORY, STORAGE & INFERENCE", font=_get_font("sans_bold", 15), fill=CYAN)
    draw.line((x + 14, y + 42, x + cw - 14, y + 42), fill=BORDER_COLOR, width=1)

    ry = y + 60
    draw.text((x + 18, ry), "SYSTEM RAM", font=_get_font("sans_bold", 13), fill=TEXT_MUTED)
    ram_pct_s = f"{snap.mem_usage_percent:.0f}%" if snap.mem_usage_percent is not None else "--%"
    draw.text((x + 18, ry + 22), ram_pct_s, font=_get_font("mono_bold", 48), fill=CYAN)
    if snap.mem_total_bytes:
        draw.text(
            (x + 175, ry + 38),
            f"{_format_bytes_gb(snap.mem_used_bytes)} / {_format_bytes_gb(snap.mem_total_bytes)}",
            font=_get_font("mono_bold", 22),
            fill=TEXT_PRIMARY,
        )
    _draw_progress_bar(draw, x + 18, ry + 86, cw - 36, 16, snap.mem_usage_percent, fill_color=CYAN)

    dy = ry + 132
    draw.text((x + 18, dy), "WORKSPACE DISK", font=_get_font("sans_bold", 13), fill=TEXT_MUTED)
    disk_pct_s = f"{snap.disk_usage_percent:.0f}%" if snap.disk_usage_percent is not None else "--%"
    draw.text((x + 18, dy + 22), disk_pct_s, font=_get_font("mono_bold", 48), fill=_usage_color(snap.disk_usage_percent))
    _draw_progress_bar(draw, x + 18, dy + 86, cw - 36, 16, snap.disk_usage_percent, fill_color=_usage_color(snap.disk_usage_percent))

    # Active inference footer card
    fy = y + mem_h - 112
    draw.rounded_rectangle((x + 16, fy, x + cw - 16, y + mem_h - 16), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
    if snap.active_runs:
        r0 = snap.active_runs[0]
        tps = r0.current_tps or r0.avg_tps
        draw.text((x + 30, fy + 14), f"RUNNING #{r0.issue_number} · {r0.current_phase.upper()}", font=_get_font("sans_bold", 15), fill=EMERALD)
        draw.text((x + 30, fy + 44), f"{tps:.1f} tok/s  ·  {r0.active_model or r0.active_tier}", font=_get_font("mono_bold", 18), fill=TEXT_PRIMARY)
    else:
        draw.text((x + 30, fy + 14), "FACTORY STATUS", font=_get_font("sans_bold", 14), fill=TEXT_MUTED)
        draw.text((x + 30, fy + 44), f"{snap.worker_state.upper()}  ·  {snap.ready_count} ready in queue", font=_get_font("mono_bold", 18), fill=SKY)


# ---------------------------------------------------------------------------
# Vertical View 5: Compact Giant-Numeral Server-Room Tower (462x1920)
# ---------------------------------------------------------------------------


def _draw_portrait_compact(
    draw: ImageDraw.ImageDraw,
    snap: HudSnapshot,
    w: int,
    h: int,
    *,
    top: int,
) -> None:
    from vibefab.hud.renderer import (
        CYAN,
        EMERALD,
        ROSE,
        SKY,
        TEXT_MUTED,
        TEXT_PRIMARY,
        TEXT_SECONDARY,
        VIOLET,
        _compact_gpu_name,
        _draw_card,
        _draw_progress_bar,
        _format_elapsed,
        _format_mb_gb,
        _get_font,
        _status_style,
        _temp_color,
        _truncate_text,
    )

    x = 14
    cw = w - 28
    gap = 16
    avail = h - top - 16
    card_h = (avail - gap * 3) // 4

    f_lbl = _get_font("sans_bold", 18)
    f_huge = _get_font("mono_bold", 82)
    f_med = _get_font("sans_bold", 26)
    f_sub = _get_font("mono", 20)

    # Panel 1: Pipeline
    py = top
    _draw_card(draw, x, py, cw, card_h, accent=CYAN)
    draw.text((x + 22, py + 20), "PIPELINE", font=f_lbl, fill=TEXT_SECONDARY)
    if snap.active_runs:
        r0 = snap.active_runs[0]
        draw.text((x + 22, py + 62), f"#{r0.issue_number}", font=f_huge, fill=CYAN)
        draw.text((x + 22, py + 178), r0.current_phase.upper(), font=f_med, fill=EMERALD)
        draw.text((x + 22, py + 222), _truncate_text(draw, r0.issue_title, f_sub, cw - 44), font=f_sub, fill=TEXT_PRIMARY)
        tps = r0.current_tps or r0.avg_tps
        draw.text((x + 22, py + card_h - 52), f"{tps:.1f} tok/s  ·  {_format_elapsed(r0.started_at)}", font=f_sub, fill=TEXT_SECONDARY)
    else:
        st_lbl, st_fg, _ = _status_style(snap.worker_state)
        draw.text((x + 22, py + 86), st_lbl, font=_get_font("mono_bold", 68), fill=st_fg)
        draw.text((x + 22, py + card_h - 56), f"{snap.ready_count} ready · {snap.delivered_count} merged", font=f_sub, fill=TEXT_SECONDARY)

    # Panel 2: Queue
    py += card_h + gap
    _draw_card(draw, x, py, cw, card_h, accent=ROSE if snap.blocked_count > 0 else VIOLET)
    draw.text((x + 22, py + 20), "QUEUE", font=f_lbl, fill=TEXT_SECONDARY)
    draw.text((x + 22, py + 62), f"{snap.ready_count} RDY", font=_get_font("mono_bold", 72), fill=SKY)
    draw.text(
        (x + 22, py + 176),
        f"{snap.review_count} PRs  ·  {snap.blocked_count} BLK",
        font=_get_font("sans_bold", 28),
        fill=ROSE if snap.blocked_count > 0 else TEXT_PRIMARY,
    )
    draw.text((x + 22, py + card_h - 52), f"30d: {snap.delivered_count} merged ({snap.success_rate_pct:.0f}%)", font=f_sub, fill=EMERALD)

    # Panel 3: CPU
    py += card_h + gap
    _draw_card(draw, x, py, cw, card_h, accent=_temp_color(snap.cpu_temp_c))
    draw.text((x + 22, py + 20), "CPU", font=f_lbl, fill=SKY)
    ct = f"{snap.cpu_temp_c:.0f}°C" if snap.cpu_temp_c is not None else "--°C"
    draw.text((x + 22, py + 62), ct, font=f_huge, fill=_temp_color(snap.cpu_temp_c))
    cu = f"LOAD {snap.cpu_usage_percent:.0f}%" if snap.cpu_usage_percent is not None else "LOAD --"
    draw.text((x + 22, py + 180), cu, font=f_med, fill=TEXT_PRIMARY)
    _draw_progress_bar(draw, x + 22, py + 228, cw - 44, 18, snap.cpu_usage_percent, fill_color=SKY)
    ms = f"RAM {snap.mem_usage_percent:.0f}%" if snap.mem_usage_percent is not None else "RAM --"
    draw.text((x + 22, py + card_h - 52), ms, font=f_sub, fill=TEXT_SECONDARY)

    # Panel 4: GPU
    py += card_h + gap
    gpu = snap.gpus[0] if snap.gpus else None
    _draw_card(draw, x, py, cw, card_h, accent=_temp_color(gpu.temperature_c if gpu else None))
    gt_lbl = _compact_gpu_name(gpu.name).upper() if gpu else "GPU"
    draw.text((x + 22, py + 20), _truncate_text(draw, gt_lbl, f_lbl, cw - 44), font=f_lbl, fill=EMERALD)
    if gpu is not None:
        gt = f"{gpu.temperature_c:.0f}°C" if gpu.temperature_c is not None else "--°C"
        draw.text((x + 22, py + 62), gt, font=f_huge, fill=_temp_color(gpu.temperature_c))
        gu = f"UTIL {gpu.utilization_percent:.0f}%" if gpu.utilization_percent is not None else "UTIL --"
        draw.text((x + 22, py + 180), gu, font=f_med, fill=TEXT_PRIMARY)
        _draw_progress_bar(draw, x + 22, py + 228, cw - 44, 18, gpu.vram_percent, fill_color=VIOLET)
        vs = (
            f"VRAM {_format_mb_gb(gpu.memory_used_mb)}/{_format_mb_gb(gpu.memory_total_mb)}"
            if gpu.memory_total_mb
            else "VRAM --"
        )
        draw.text((x + 22, py + card_h - 52), vs, font=f_sub, fill=VIOLET)
    else:
        draw.text((x + 22, py + 96), "NO GPU", font=_get_font("mono_bold", 62), fill=TEXT_MUTED)
        draw.text((x + 22, py + card_h - 52), f"DISK {snap.disk_usage_percent:.0f}%" if snap.disk_usage_percent is not None else "", font=f_sub, fill=TEXT_SECONDARY)


# ---------------------------------------------------------------------------
# Vertical Idle & Parallel Worker Sub-Panels
# ---------------------------------------------------------------------------


def _draw_portrait_idle_panel(
    draw: ImageDraw.ImageDraw,
    snap: HudSnapshot,
    *,
    x: int,
    y: int,
    w: int,
    h: int,
) -> None:
    from vibefab.hud.renderer import (
        AMBER,
        BORDER_COLOR,
        CARD_INNER_BG,
        ROSE,
        SKY,
        TEXT_MUTED,
        TEXT_SECONDARY,
        _draw_pill,
        _format_tokens,
        _get_font,
        _status_style,
        _text_width,
        _truncate_text,
    )

    if not snap.factory_online:
        headline, color, detail = (
            "CONTROL PLANE OFFLINE",
            ROSE,
            "Live server thermals active · waiting for vibefab ui",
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
            f"{snap.ready_count} ready issues · "
            + ("daemon watching" if snap.daemon_running else "manual mode"),
        )

    draw.rounded_rectangle((x, y, x + w, y + 128), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
    draw.text((x + 16, y + 22), headline, font=_get_font("sans_bold", 22), fill=color)
    draw.text((x + 16, y + 66), _truncate_text(draw, detail, _get_font("sans", 15), w - 32), font=_get_font("sans", 15), fill=TEXT_SECONDARY)

    if snap.recent_runs:
        last = snap.recent_runs[0]
        ly = y + 146
        lh = max(160, h - 150)
        draw.rounded_rectangle((x, ly, x + w, ly + lh), radius=10, fill=CARD_INNER_BG, outline=BORDER_COLOR, width=1)
        draw.text((x + 16, ly + 14), "LAST COMPLETED RUN", font=_get_font("sans_bold", 12), fill=TEXT_MUTED)
        st_lbl, st_fg, st_bg = _status_style(last.final_status)
        st_w = _text_width(draw, st_lbl, _get_font("sans_bold", 12)) + 20
        _draw_pill(draw, x + w - 14 - st_w, ly + 10, st_lbl, fg=st_fg, bg=st_bg, font=_get_font("sans_bold", 12), pad_x=10, height=24)

        _draw_wrapped_title(draw, f"#{last.issue_number}  {last.issue_title or last.run_id}", x=x + 16, y=ly + 48, w=w - 32, font_size=19, max_lines=2)
        pr_str = f"PR #{last.pr_number}" if last.pr_number else "No PR"
        stats = f"{pr_str}  ·  {_format_tokens(last.total_tokens)} tok  ·  {last.avg_tps:.1f} t/s"
        draw.text((x + 16, ly + lh - 38), stats, font=_get_font("mono_bold", 15), fill=TEXT_SECONDARY)


def _draw_portrait_parallel_stack(
    draw: ImageDraw.ImageDraw,
    runs: tuple[HudActiveRun, ...],
    *,
    x: int,
    y: int,
    w: int,
    h: int,
) -> None:
    from vibefab.hud.renderer import (
        _PHASE_ALIASES,
        _PIPELINE_PHASES,
        BORDER_COLOR,
        CARD_INNER_BG,
        CYAN,
        CYAN_DIM,
        TEXT_SECONDARY,
        _draw_pill,
        _draw_progress_bar,
        _format_elapsed,
        _format_tokens,
        _get_font,
        _text_width,
    )

    visible = runs[:4]
    gap = 12
    row_h = min(176, (h - gap * (len(visible) - 1)) // len(visible))
    for idx, run in enumerate(visible):
        ry = y + idx * (row_h + gap)
        draw.rounded_rectangle(
            (x, ry, x + w, ry + row_h),
            radius=10,
            fill=CARD_INNER_BG,
            outline=CYAN if idx == 0 else BORDER_COLOR,
            width=1,
        )
        draw.text((x + 14, ry + 12), f"#{run.issue_number}", font=_get_font("mono_bold", 22), fill=CYAN)
        ph = run.current_phase.upper()[:10]
        pw = _text_width(draw, ph, _get_font("sans_bold", 12)) + 20
        _draw_pill(draw, x + w - 14 - pw, ry + 12, ph, fg=CYAN, bg=CYAN_DIM, font=_get_font("sans_bold", 12), pad_x=10, height=24)

        _draw_wrapped_title(draw, run.issue_title, x=x + 14, y=ry + 44, w=w - 28, font_size=16, max_lines=2)

        phase_idx = _PHASE_ALIASES.get(run.current_phase.lower(), 0)
        pct = ((phase_idx + 1) / len(_PIPELINE_PHASES)) * 100.0
        _draw_progress_bar(draw, x + 14, ry + row_h - 46, w - 28, 10, pct, fill_color=CYAN)

        tps = run.current_tps if run.current_tps > 0 else run.avg_tps
        meta = f"Step {run.current_step}/{run.max_steps or '?'} · {tps:.1f} t/s · {_format_tokens(run.total_tokens)} · {_format_elapsed(run.started_at)}"
        draw.text((x + 14, ry + row_h - 28), meta, font=_get_font("mono", 13), fill=TEXT_SECONDARY)
